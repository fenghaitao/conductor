"""Tests for ScriptExecutor.

Tests cover:
- Simple command execution with stdout capture
- Command with args
- Non-zero exit code capture
- Stderr capture
- Timeout handling
- Custom environment variables
- Working directory
- Jinja2 template rendering in command/args
- Command not found error
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile

import pytest

from conductor.config.schema import AgentDef
from conductor.exceptions import ExecutionError
from conductor.executor.script import ScriptExecutor, ScriptOutput


@pytest.fixture
def executor() -> ScriptExecutor:
    """Create a ScriptExecutor instance."""
    return ScriptExecutor()


class TestScriptOutput:
    """Tests for ScriptOutput dataclass."""

    def test_script_output_fields(self) -> None:
        """Test ScriptOutput has correct fields."""
        output = ScriptOutput(stdout="hello\n", stderr="", exit_code=0)
        assert output.stdout == "hello\n"
        assert output.stderr == ""
        assert output.exit_code == 0


class TestScriptExecutorBasic:
    """Tests for basic script execution."""

    @pytest.mark.asyncio
    async def test_simple_echo(self, executor: ScriptExecutor) -> None:
        """Test simple command captures stdout."""
        agent = AgentDef(
            name="test_echo",
            type="script",
            command=sys.executable,
            args=["-c", "print('hello')"],
        )
        output = await executor.execute(agent, {})
        assert output.stdout.strip() == "hello"
        assert output.exit_code == 0

    @pytest.mark.asyncio
    async def test_command_with_multiple_args(self, executor: ScriptExecutor) -> None:
        """Test command with multiple arguments."""
        agent = AgentDef(
            name="test_printf",
            type="script",
            command=sys.executable,
            args=[
                "-c",
                "import sys; print(sys.argv[1] + ' ' + sys.argv[2], end='')",
                "hello",
                "world",
            ],
        )
        output = await executor.execute(agent, {})
        assert output.stdout == "hello world"
        assert output.exit_code == 0

    @pytest.mark.asyncio
    async def test_failing_command_exit_code(self, executor: ScriptExecutor) -> None:
        """Test that non-zero exit code is captured correctly (not 0)."""
        agent = AgentDef(
            name="test_false",
            type="script",
            command=sys.executable,
            args=["-c", "import sys; sys.exit(1)"],
        )
        output = await executor.execute(agent, {})
        assert output.exit_code == 1
        assert output.exit_code != 0

    @pytest.mark.asyncio
    async def test_stderr_captured(self, executor: ScriptExecutor) -> None:
        """Test that stderr is captured separately from stdout."""
        agent = AgentDef(
            name="test_stderr",
            type="script",
            command=sys.executable,
            args=["-c", "import sys; print('out'); print('err', file=sys.stderr)"],
        )
        output = await executor.execute(agent, {})
        assert "out" in output.stdout
        assert "err" in output.stderr

    @pytest.mark.skipif(shutil.which("sh") is None, reason="POSIX sh required")
    def test_script_inherits_engine_stdin(self) -> None:
        """Test that workflow script steps inherit the engine's stdin."""
        runner = (
            "import asyncio, json, sys\n"
            "from unittest.mock import MagicMock\n"
            "from conductor.config.schema import (\n"
            "    AgentDef, RouteDef, RuntimeConfig, WorkflowConfig, WorkflowDef\n"
            ")\n"
            "from conductor.engine.workflow import WorkflowEngine\n"
            "config = WorkflowConfig(\n"
            "    workflow=WorkflowDef(\n"
            "        name='stdin-test',\n"
            "        entry_point='reader',\n"
            "        runtime=RuntimeConfig(provider='copilot'),\n"
            "    ),\n"
            "    agents=[\n"
            "        AgentDef(\n"
            "            name='reader',\n"
            "            type='script',\n"
            "            command='sh',\n"
            "            args=['-c', 'read -r x; echo got:$x'],\n"
            "            routes=[RouteDef(to='$end')],\n"
            "        ),\n"
            "    ],\n"
            "    output={'stdout': '{{ reader.output.stdout }}'},\n"
            ")\n"
            "result = asyncio.run(WorkflowEngine(config, MagicMock()).run({}))\n"
            "sys.stdout.write(json.dumps(result))\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", runner],
            input="hello\n",
            text=True,
            capture_output=True,
            timeout=10,
            check=True,
        )
        payload = json.loads(completed.stdout)
        assert payload["stdout"].strip() == "got:hello"

    @pytest.mark.skipif(os.name != "posix", reason="POSIX file descriptor semantics")
    @pytest.mark.asyncio
    async def test_custodian_does_not_leak_fds_to_script(self, executor: ScriptExecutor) -> None:
        """Test that internal custodian pipes are not leaked to the child command."""
        probe = (
            "import json, os\n"
            "open_fds = []\n"
            "for fd in range(3, 64):\n"
            "    try:\n"
            "        os.fstat(fd)\n"
            "        open_fds.append(fd)\n"
            "    except OSError:\n"
            "        pass\n"
            "print(json.dumps(open_fds))\n"
        )
        parent_open_fds: set[int] = set()
        for fd in range(3, 64):
            try:
                os.fstat(fd)
                if os.get_inheritable(fd):
                    parent_open_fds.add(fd)
            except OSError:
                pass
        agent = AgentDef(
            name="fd_probe",
            type="script",
            command=sys.executable,
            args=["-c", probe],
        )
        output = await executor.execute(agent, {})
        assert output.exit_code == 0
        child_fds = set(json.loads(output.stdout.strip()))
        assert child_fds <= parent_open_fds

    @pytest.mark.skipif(
        os.name != "posix" or shutil.which("sh") is None,
        reason="POSIX sh and process-group semantics required",
    )
    @pytest.mark.asyncio
    async def test_background_process_survives_across_steps_and_stops_on_workflow_exit(
        self,
    ) -> None:
        """Background jobs started in step 1 remain alive in step 2 and stop when run ends."""
        from unittest.mock import MagicMock

        from conductor.config.schema import RouteDef, RuntimeConfig, WorkflowConfig, WorkflowDef
        from conductor.engine.workflow import WorkflowEngine

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="bg-survival-test",
                entry_point="start_bg",
                runtime=RuntimeConfig(provider="copilot"),
            ),
            agents=[
                AgentDef(
                    name="start_bg",
                    type="script",
                    command="sh",
                    args=["-c", "sleep 60 >/dev/null 2>&1 & echo $!"],
                    routes=[RouteDef(to="check_bg")],
                ),
                AgentDef(
                    name="check_bg",
                    type="script",
                    command=sys.executable,
                    args=[
                        "-c",
                        "import os, sys; pid = int(sys.argv[1].strip()); "
                        "os.kill(pid, 0); print(f'alive:{pid}')",
                        "{{ start_bg.output.stdout }}",
                    ],
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "bg_pid": "{{ start_bg.output.stdout }}",
                "check": "{{ check_bg.output.stdout }}",
            },
        )

        bg_pid: int | None = None
        try:
            result = await WorkflowEngine(config, MagicMock()).run({})
            bg_pid = int(str(result["bg_pid"]).strip())
            assert str(result["check"]).strip() == f"alive:{bg_pid}"

            # Once the workflow run completes, the retained lifeline closes and
            # the background process group is terminated promptly.
            async with asyncio.timeout(3):
                while True:
                    try:
                        os.kill(bg_pid, 0)
                    except ProcessLookupError:
                        break
                    await asyncio.sleep(0.02)
        finally:
            if bg_pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(bg_pid, signal.SIGKILL)
                with contextlib.suppress(ProcessLookupError):
                    os.kill(bg_pid, signal.SIGKILL)

    @pytest.mark.skipif(
        os.name != "posix" or shutil.which("sh") is None,
        reason="POSIX PTY and sh required",
    )
    def test_script_reads_typed_pty_stdin(self) -> None:
        """Scripts read typed input from an inherited controlling PTY stdin without EIO."""
        import pty

        master_fd, slave_fd = pty.openpty()
        runner = (
            "import asyncio, fcntl, json, os, sys, termios\n"
            "from unittest.mock import MagicMock\n"
            "from conductor.config.schema import (\n"
            "    AgentDef, RouteDef, RuntimeConfig, WorkflowConfig, WorkflowDef\n"
            ")\n"
            "from conductor.engine.workflow import WorkflowEngine\n"
            "tty_fd = int(sys.argv[1])\n"
            "os.setsid()\n"
            "fcntl.ioctl(tty_fd, termios.TIOCSCTTY, 0)\n"
            "os.dup2(tty_fd, 0)\n"
            "if tty_fd > 0:\n"
            "    os.close(tty_fd)\n"
            "config = WorkflowConfig(\n"
            "    workflow=WorkflowDef(\n"
            "        name='pty-stdin-test',\n"
            "        entry_point='reader',\n"
            "        runtime=RuntimeConfig(provider='copilot'),\n"
            "    ),\n"
            "    agents=[\n"
            "        AgentDef(\n"
            "            name='reader',\n"
            "            type='script',\n"
            "            command='sh',\n"
            "            args=['-c', 'read -r x; echo got:$x'],\n"
            "            routes=[RouteDef(to='$end')],\n"
            "        ),\n"
            "    ],\n"
            "    output={'stdout': '{{ reader.output.stdout }}'},\n"
            ")\n"
            "result = asyncio.run(WorkflowEngine(config, MagicMock()).run({}))\n"
            "sys.stdout.write(json.dumps(result))\n"
        )
        try:
            os.write(master_fd, b"hello\n")
            completed = subprocess.run(
                [sys.executable, "-c", runner, str(slave_fd)],
                pass_fds=(slave_fd,),
                text=True,
                capture_output=True,
                timeout=10,
                check=True,
            )
        finally:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
            with contextlib.suppress(OSError):
                os.close(master_fd)

        payload = json.loads(completed.stdout)
        assert payload["stdout"].strip() == "got:hello"

    @pytest.mark.skipif(
        os.name != "posix" or shutil.which("sh") is None,
        reason="POSIX sh and pipe poll semantics required",
    )
    @pytest.mark.asyncio
    async def test_lifeline_scope_reentrant_and_dead_peer_skips_killpg(
        self, executor: ScriptExecutor, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nested lifeline scopes share the outer run and dead peers never signal recycled PGIDs."""
        from conductor.executor.script import _RetainedScriptLifeline, script_lifeline_scope

        bg_pid: int | None = None
        try:
            with script_lifeline_scope():
                with script_lifeline_scope():
                    agent = AgentDef(
                        name="nested_bg",
                        type="script",
                        command="sh",
                        args=["-c", "sleep 60 >/dev/null 2>&1 & echo $!"],
                    )
                    output = await executor.execute(agent, {})
                    bg_pid = int(output.stdout.strip())
                # Exiting the nested scope must NOT kill the background process.
                os.kill(bg_pid, 0)

            # Exiting the outermost scope terminates the background process group.
            async with asyncio.timeout(3):
                while True:
                    try:
                        os.kill(bg_pid, 0)
                    except ProcessLookupError:
                        break
                    await asyncio.sleep(0.02)
        finally:
            if bg_pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(bg_pid, signal.SIGKILL)
                with contextlib.suppress(ProcessLookupError):
                    os.kill(bg_pid, signal.SIGKILL)

        # Once all readers close (POLLERR), neither close_if_dead nor
        # terminate_and_close may signal a potentially recycled PGID.
        killpg_calls: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))

        r1, w1 = os.pipe()
        os.close(r1)
        assert _RetainedScriptLifeline(fd=w1, pgid=999999).close_if_dead() is True
        with pytest.raises(OSError):
            os.fstat(w1)

        r2, w2 = os.pipe()
        os.close(r2)
        _RetainedScriptLifeline(fd=w2, pgid=999999).terminate_and_close()
        with pytest.raises(OSError):
            os.fstat(w2)
        assert killpg_calls == []


class TestScriptExecutorTimeout:
    """Tests for script timeout handling."""

    @pytest.mark.asyncio
    async def test_timeout_kills_process(self, executor: ScriptExecutor) -> None:
        """Test that timeout kills process and raises ExecutionError."""
        agent = AgentDef(
            name="test_timeout",
            type="script",
            command=sys.executable,
            args=["-c", "import time; time.sleep(10)"],
            timeout=1,
        )
        with pytest.raises(ExecutionError, match="timed out after 1s"):
            await executor.execute(agent, {})

    @pytest.mark.asyncio
    async def test_no_timeout_default(self, executor: ScriptExecutor) -> None:
        """Test that no timeout allows command to complete."""
        agent = AgentDef(
            name="test_quick",
            type="script",
            command=sys.executable,
            args=["-c", "print('fast')"],
        )
        output = await executor.execute(agent, {})
        assert output.exit_code == 0

    async def test_cancellation_reaps_process_before_propagating(
        self, executor: ScriptExecutor, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent = AgentDef(
            name="test_cancel",
            type="script",
            command=sys.executable,
            args=["-c", "import time; time.sleep(60)"],
        )
        loop = asyncio.get_running_loop()
        create = loop.subprocess_exec
        started: asyncio.Future[asyncio.SubprocessTransport] = loop.create_future()

        async def capture(*args, **kwargs):
            transport, protocol = await create(*args, **kwargs)
            started.set_result(transport)
            return transport, protocol

        monkeypatch.setattr(loop, "subprocess_exec", capture)
        task = asyncio.create_task(executor.execute(agent, {}))
        async with asyncio.timeout(5):
            transport = await started
            try:
                assert transport.get_returncode() is None
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert transport.get_returncode() is not None
            finally:
                transport.close()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX process-group behavior")
    @pytest.mark.parametrize("termination", ["cancel", "timeout", "escaped-descendant"])
    async def test_script_cleanup_with_descendant_holding_output_pipes(
        self, executor: ScriptExecutor, termination: str
    ) -> None:
        ready: asyncio.Future[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
            asyncio.get_running_loop().create_future()
        )
        server = await asyncio.start_server(
            lambda reader, writer: ready.set_result((reader, writer)), "127.0.0.1", 0
        )
        port = server.sockets[0].getsockname()[1]
        # The script leader exits immediately. Its child retains both output pipes
        # and signals readiness only after it has been reparented.
        child = (
            "import os, socket, sys, time\n"
            "if sys.argv[3] == 'escaped-descendant': os.setsid()\n"
            "while os.getppid() == int(sys.argv[2]): time.sleep(0.01)\n"
            "with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=10) as sock:\n"
            "    sock.recv(1)"
        )
        agent = AgentDef(
            name="spawn_descendant",
            type="script",
            command=sys.executable,
            args=[
                "-c",
                "import os, subprocess, sys; "
                'subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2], '
                "str(os.getpid()), sys.argv[3]])",
                child,
                str(port),
                termination,
            ],
            timeout=1 if termination == "timeout" else None,
        )
        task = asyncio.create_task(executor.execute(agent, {}))
        async with server:
            try:
                reader, _ = await asyncio.wait_for(asyncio.shield(ready), timeout=5)
                if termination != "timeout":
                    task.cancel()
                # Unlike wait_for, wait does not send an extra cancellation
                # that could interrupt cleanup and hide an unbounded drain.
                done, _ = await asyncio.wait({task}, timeout=4)
                assert task in done, "script cleanup waited on an inherited output pipe"
                if termination == "timeout":
                    with pytest.raises(ExecutionError, match="timed out"):
                        await task
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                if termination != "escaped-descendant":
                    assert await asyncio.wait_for(reader.read(1), timeout=2) == b""
                # A child which deliberately creates its own session can escape
                # the group; cleanup must still return (above) with its pipes open.
            finally:
                if ready.done():
                    _, writer = ready.result()
                    writer.close()
                    await writer.wait_closed()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX process-group behavior")
    @pytest.mark.parametrize(
        "sig_name",
        ["SIGHUP", "SIGTERM", "SIGKILL"],
    )
    async def test_engine_process_group_kill_terminates_script(self, sig_name: str) -> None:
        """Killing the engine process group stops the running script and its descendants."""
        sig = getattr(signal, sig_name)
        ready: asyncio.Future[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
            asyncio.get_running_loop().create_future()
        )
        server = await asyncio.start_server(
            lambda reader, writer: ready.set_result((reader, writer))
            if not ready.done()
            else writer.close(),
            "127.0.0.1",
            0,
        )
        port = server.sockets[0].getsockname()[1]

        sleep_script = (
            "import os, socket, subprocess, sys, time\n"
            "sock = socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=10)\n"
            "os.set_inheritable(sock.fileno(), True)\n"
            "child = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            "    close_fds=False,\n"
            ")\n"
            "sock.sendall(f'{os.getpid()},{child.pid}\\n'.encode('ascii'))\n"
            "time.sleep(60)\n"
        )
        engine_runner = (
            "import asyncio, sys\n"
            "from unittest.mock import MagicMock\n"
            "from conductor.config.schema import (\n"
            "    AgentDef, RouteDef, RuntimeConfig, WorkflowConfig, WorkflowDef\n"
            ")\n"
            "from conductor.engine.workflow import WorkflowEngine\n"
            "config = WorkflowConfig(\n"
            "    workflow=WorkflowDef(\n"
            "        name='pgkill-test',\n"
            "        entry_point='sleeper',\n"
            "        runtime=RuntimeConfig(provider='copilot'),\n"
            "    ),\n"
            "    agents=[\n"
            "        AgentDef(\n"
            "            name='sleeper',\n"
            "            type='script',\n"
            "            command=sys.executable,\n"
            "            args=['-c', sys.argv[1], sys.argv[2]],\n"
            "            routes=[RouteDef(to='$end')],\n"
            "        ),\n"
            "    ],\n"
            ")\n"
            "asyncio.run(WorkflowEngine(config, MagicMock()).run({}))\n"
        )

        engine_proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            engine_runner,
            sleep_script,
            str(port),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        script_pid: int | None = None
        descendant_pid: int | None = None
        async with server:
            try:
                reader, _ = await asyncio.wait_for(asyncio.shield(ready), timeout=10)
                line = await asyncio.wait_for(reader.readline(), timeout=10)
                pid_parts = line.decode("ascii").strip().split(",")
                script_pid = int(pid_parts[0])
                descendant_pid = int(pid_parts[1])

                # Script runs in its own process group outside the engine's group.
                assert os.getpgid(script_pid) != engine_proc.pid

                os.killpg(engine_proc.pid, sig)
                await asyncio.wait_for(engine_proc.wait(), timeout=5)

                # Socket reaches EOF only when BOTH script_pid and descendant_pid exit.
                assert await asyncio.wait_for(reader.read(1), timeout=3) == b""

                async with asyncio.timeout(3):
                    for target_pid in (script_pid, descendant_pid):
                        while True:
                            try:
                                os.kill(target_pid, 0)
                            except ProcessLookupError:
                                break
                            await asyncio.sleep(0.02)
            finally:
                if ready.done():
                    _, writer = ready.result()
                    writer.close()
                    with contextlib.suppress(Exception):
                        await writer.wait_closed()
                if engine_proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(engine_proc.pid, signal.SIGKILL)
                    await engine_proc.wait()
                for leftover_pid in (script_pid, descendant_pid):
                    if leftover_pid is not None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(leftover_pid, signal.SIGKILL)
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(leftover_pid, signal.SIGKILL)


class TestScriptExecutorEnvironment:
    """Tests for environment variable handling."""

    @pytest.mark.asyncio
    async def test_custom_env_passed(self, executor: ScriptExecutor) -> None:
        """Test that custom environment variables are passed to subprocess."""
        agent = AgentDef(
            name="test_env",
            type="script",
            command=sys.executable,
            args=["-c", "import os; print(os.environ['MY_TEST_VAR'])"],
            env={"MY_TEST_VAR": "custom_value"},
        )
        output = await executor.execute(agent, {})
        assert "custom_value" in output.stdout

    @pytest.mark.asyncio
    async def test_env_merges_with_os_environ(self, executor: ScriptExecutor) -> None:
        """Test that agent env merges with process environment."""
        agent = AgentDef(
            name="test_env_merge",
            type="script",
            command=sys.executable,
            args=["-c", "import os; print(os.environ.get('PATH', ''))"],
            env={"MY_EXTRA": "val"},
        )
        output = await executor.execute(agent, {})
        # PATH should still be available from os.environ
        assert output.stdout.strip() != ""

    @pytest.mark.asyncio
    async def test_env_values_not_jinja2_rendered(self, executor: ScriptExecutor) -> None:
        """Test that env values are passed as-is (not rendered through Jinja2 engine).

        This is intentional: env var values are static strings resolved by the
        YAML loader's ${VAR:-default} pass, not by the Jinja2 template engine.
        Jinja2 syntax in env values is treated as a literal string.
        """
        agent = AgentDef(
            name="test_env_no_render",
            type="script",
            command=sys.executable,
            args=["-c", "import os; print(os.environ['MY_VAR'])"],
            env={"MY_VAR": "{{ literal_braces }}"},
        )
        output = await executor.execute(agent, {"literal_braces": "should_not_appear"})
        # The env value is passed literally, not rendered through Jinja2
        assert "{{ literal_braces }}" in output.stdout


class TestScriptExecutorWorkingDir:
    """Tests for working directory handling."""

    @pytest.mark.asyncio
    async def test_working_dir_respected(self, executor: ScriptExecutor) -> None:
        """Test that working_dir is used by subprocess."""
        with tempfile.TemporaryDirectory() as tmpdir:
            agent = AgentDef(
                name="test_cwd",
                type="script",
                command=sys.executable,
                args=["-c", "import os; print(os.getcwd())"],
                working_dir=tmpdir,
            )
            output = await executor.execute(agent, {})
            # Resolve symlinks for macOS /tmp -> /private/tmp
            assert os.path.realpath(output.stdout.strip()) == os.path.realpath(tmpdir)

    @pytest.mark.asyncio
    async def test_working_dir_with_jinja2_template(self, executor: ScriptExecutor) -> None:
        """Test that working_dir supports Jinja2 template rendering."""
        with tempfile.TemporaryDirectory() as tmpdir:
            agent = AgentDef(
                name="test_cwd_tpl",
                type="script",
                command=sys.executable,
                args=["-c", "import os; print(os.getcwd())"],
                working_dir="{{ target_dir }}",
            )
            output = await executor.execute(agent, {"target_dir": tmpdir})
            assert os.path.realpath(output.stdout.strip()) == os.path.realpath(tmpdir)


class TestScriptExecutorTemplating:
    """Tests for Jinja2 template rendering in command/args."""

    @pytest.mark.asyncio
    async def test_template_in_command(self, executor: ScriptExecutor) -> None:
        """Test Jinja2 template rendering in command field."""
        agent = AgentDef(
            name="test_cmd_tpl",
            type="script",
            command="{{ cmd }}",
            args=["-c", "print('ok')"],
        )
        output = await executor.execute(agent, {"cmd": sys.executable})
        assert output.exit_code == 0

    @pytest.mark.asyncio
    async def test_template_in_args(self, executor: ScriptExecutor) -> None:
        """Test Jinja2 template rendering in args."""
        agent = AgentDef(
            name="test_args_tpl",
            type="script",
            command=sys.executable,
            args=["-c", "print('{{ greeting }}')"],
        )
        output = await executor.execute(agent, {"greeting": "hi there"})
        assert "hi there" in output.stdout

    @pytest.mark.asyncio
    async def test_template_with_workflow_context(self, executor: ScriptExecutor) -> None:
        """Test template rendering with nested workflow context."""
        agent = AgentDef(
            name="test_ctx_tpl",
            type="script",
            command=sys.executable,
            args=["-c", "print('{{ workflow.input.message }}')"],
        )
        context = {"workflow": {"input": {"message": "from workflow"}}}
        output = await executor.execute(agent, context)
        assert "from workflow" in output.stdout


class TestScriptExecutorErrors:
    """Tests for error handling."""

    @pytest.mark.asyncio
    async def test_command_not_found(self, executor: ScriptExecutor) -> None:
        """Test that command not found raises ExecutionError."""
        agent = AgentDef(
            name="test_notfound",
            type="script",
            command="definitely_not_a_real_command_xyz123",
        )
        with pytest.raises(ExecutionError, match="command not found"):
            await executor.execute(agent, {})

    @pytest.mark.asyncio
    async def test_specific_exit_code(self, executor: ScriptExecutor) -> None:
        """Test that specific exit codes are captured correctly."""
        agent = AgentDef(
            name="test_exit42",
            type="script",
            command=sys.executable,
            args=["-c", "import sys; sys.exit(42)"],
        )
        output = await executor.execute(agent, {})
        assert output.exit_code == 42
