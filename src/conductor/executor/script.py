"""Script execution for Conductor workflow steps.

This module provides the ScriptExecutor class for running shell commands
as workflow steps, capturing stdout/stderr and exit codes.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import errno
import os
import select
import signal
import sys
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

from conductor.exceptions import ExecutionError
from conductor.executor.template import TemplateRenderer

_PIPE_DRAIN_TIMEOUT_SECONDS = 1.0
_WINDOWS_TREE_KILL_TIMEOUT_SECONDS = 2.0

# Lightweight POSIX custodian executed with ``python -E -S -c``.
# Runs in its own session (``start_new_session=True``) so signals aimed at the
# engine process group do not kill the custodian before it cleans up and so its
# forked command is not an orphaned background group in the terminal session
# (allowing both piped and typed PTY ``stdin`` reads to succeed). Places the
# target command in a dedicated process group, closes internal fds before exec,
# and kills the command's process group when the engine's lifeline pipe hits EOF.
_POSIX_CUSTODIAN_PROGRAM = """
import errno, os, resource, select, signal, sys

for _sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
    signal.signal(_sig, signal.SIG_IGN)

lifeline_fd = int(sys.argv[1])
status_fd = int(sys.argv[2])
cmd = sys.argv[3]
argv = sys.argv[3:]

os.set_inheritable(lifeline_fd, False)
os.set_inheritable(status_fd, False)

sig_r, sig_w = os.pipe()
os.set_blocking(sig_r, False)
os.set_blocking(sig_w, False)
signal.signal(signal.SIGCHLD, lambda *_: None)
signal.set_wakeup_fd(sig_w, warn_on_full_buffer=False)

if select.select([lifeline_fd], [], [], 0)[0]:
    try:
        alive = os.read(lifeline_fd, 1)
    except OSError:
        alive = b""
    if not alive:
        os._exit(1)

exec_r, exec_w = os.pipe()
pid = os.fork()
if pid == 0:
    try:
        os.setpgid(0, 0)
        signal.set_wakeup_fd(-1)
        for _sig in (
            signal.SIGINT,
            signal.SIGTERM,
            signal.SIGHUP,
            signal.SIGQUIT,
            signal.SIGCHLD,
            signal.SIGPIPE,
        ):
            signal.signal(_sig, signal.SIG_DFL)
        os.execvp(cmd, argv)
    except OSError as exc:
        err_num = exc.errno if exc.errno is not None else errno.ENOEXEC
        msg = f"{err_num}\\0{exc.strerror or str(exc)}\\0{exc.filename or ''}".encode(
            "utf-8", "surrogateescape"
        )
        try:
            os.write(exec_w, msg)
        except OSError:
            pass
        os._exit(127)

try:
    os.setpgid(pid, pid)
except OSError:
    pass
os.close(exec_w)

chunks = []
while True:
    try:
        chunk = os.read(exec_r, 4096)
    except InterruptedError:
        continue
    if not chunk:
        break
    chunks.append(chunk)
os.close(exec_r)

err_bytes = b"".join(chunks)
if err_bytes:
    while True:
        try:
            os.waitpid(pid, 0)
            break
        except InterruptedError:
            continue
        except ChildProcessError:
            break
    try:
        os.write(status_fd, b"ERR\\0" + err_bytes)
    except OSError:
        pass
    os.close(status_fd)
    os._exit(127)

try:
    os.write(status_fd, f"PID\\0{pid}".encode("ascii"))
except OSError:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    while True:
        try:
            os.waitpid(pid, 0)
            break
        except InterruptedError:
            continue
        except ChildProcessError:
            break
    os._exit(1)
finally:
    os.close(status_fd)

devnull = os.open(os.devnull, os.O_RDWR)
for target_fd in (0, 1, 2):
    try:
        os.dup2(devnull, target_fd)
    except OSError:
        pass
if devnull > 2:
    os.close(devnull)

while True:
    try:
        wpid, wstatus = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        wpid, wstatus = pid, 0
    if wpid == pid:
        break
    try:
        rlist, _, _ = select.select([lifeline_fd, sig_r], [], [])
    except InterruptedError:
        continue
    if sig_r in rlist:
        try:
            while os.read(sig_r, 1024):
                pass
        except BlockingIOError:
            pass
    if lifeline_fd in rlist:
        try:
            data = os.read(lifeline_fd, 1)
        except InterruptedError:
            continue
        except OSError:
            data = b""
        if not data:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            while True:
                try:
                    _, wstatus = os.waitpid(pid, 0)
                    break
                except InterruptedError:
                    continue
                except ChildProcessError:
                    wstatus = 0
                    break
            break

try:
    os.killpg(pid, 0)
    group_alive = True
except ProcessLookupError:
    group_alive = False
except PermissionError:
    group_alive = True

if group_alive:
    try:
        watcher_pid = os.fork()
    except OSError:
        watcher_pid = -1
    if watcher_pid == 0:
        signal.set_wakeup_fd(-1)
        os.close(sig_r)
        os.close(sig_w)
        while True:
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                os._exit(0)
            except PermissionError:
                pass
            try:
                rlist, _, _ = select.select([lifeline_fd], [], [], 0.1)
            except InterruptedError:
                continue
            if rlist:
                try:
                    data = os.read(lifeline_fd, 1)
                except InterruptedError:
                    continue
                except OSError:
                    data = b""
                if not data:
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    os._exit(0)

if os.WIFEXITED(wstatus):
    os._exit(os.WEXITSTATUS(wstatus))
if os.WIFSIGNALED(wstatus):
    term_sig = os.WTERMSIG(wstatus)
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (OSError, ValueError):
        pass
    if term_sig not in (signal.SIGKILL, signal.SIGSTOP):
        signal.signal(term_sig, signal.SIG_DFL)
    os.kill(os.getpid(), term_sig)
    os._exit(128 + term_sig)
os._exit(1)
"""


def _is_process_group_alive(pgid: int) -> bool:
    """Return True if at least one process still belongs to ``pgid`` on POSIX."""
    if os.name != "posix":
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _has_lifeline_peer(fd: int) -> bool:
    """Return False once all readers of the lifeline pipe have closed."""
    if os.name != "posix":
        return False
    poll_fn = getattr(select, "poll", None)
    if poll_fn is None:
        return True
    err_mask = (
        getattr(select, "POLLERR", 0)
        | getattr(select, "POLLHUP", 0)
        | getattr(select, "POLLNVAL", 0)
    )
    try:
        poller = poll_fn()
        poller.register(fd, err_mask)
        return not any(ev & err_mask for _, ev in poller.poll(0))
    except OSError:
        return False


@dataclass
class _RetainedScriptLifeline:
    """Open lifeline write-fd keeping a background script process group alive."""

    fd: int
    pgid: int

    def close_if_dead(self) -> bool:
        if _has_lifeline_peer(self.fd) and _is_process_group_alive(self.pgid):
            return False
        with contextlib.suppress(OSError):
            os.close(self.fd)
        return True

    def terminate_and_close(self) -> None:
        has_peer = _has_lifeline_peer(self.fd)
        with contextlib.suppress(OSError):
            os.close(self.fd)
        if has_peer and os.name == "posix":
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.pgid, signal.SIGKILL)


class _ScriptLifelineScope:
    """Run-scoped collector for background script process-group lifelines."""

    def __init__(self) -> None:
        self._entries: list[_RetainedScriptLifeline] = []
        self._closed = False

    def prune_dead(self) -> None:
        if self._entries:
            self._entries = [entry for entry in self._entries if not entry.close_if_dead()]

    def retain(self, fd: int, pgid: int) -> None:
        entry = _RetainedScriptLifeline(fd=fd, pgid=pgid)
        if self._closed:
            entry.terminate_and_close()
            return
        self.prune_dead()
        if not entry.close_if_dead():
            self._entries.append(entry)

    def close(self) -> None:
        self._closed = True
        entries, self._entries = self._entries, []
        for entry in entries:
            entry.terminate_and_close()


_ACTIVE_SCRIPT_LIFELINE_SCOPE: ContextVar[_ScriptLifelineScope | None] = ContextVar(
    "_ACTIVE_SCRIPT_LIFELINE_SCOPE", default=None
)
_STANDALONE_LIFELINES_LOCK = threading.Lock()
_STANDALONE_LIFELINES: list[_RetainedScriptLifeline] = []
_STANDALONE_ATEXIT_REGISTERED = False


def _cleanup_standalone_lifelines() -> None:
    with _STANDALONE_LIFELINES_LOCK:
        entries = list(_STANDALONE_LIFELINES)
        _STANDALONE_LIFELINES.clear()
    for entry in entries:
        entry.terminate_and_close()


def _prune_active_lifelines() -> None:
    scope = _ACTIVE_SCRIPT_LIFELINE_SCOPE.get()
    if scope is not None:
        scope.prune_dead()
    with _STANDALONE_LIFELINES_LOCK:
        if _STANDALONE_LIFELINES:
            _STANDALONE_LIFELINES[:] = [
                entry for entry in _STANDALONE_LIFELINES if not entry.close_if_dead()
            ]


def _retain_script_lifeline(fd: int, pgid: int) -> None:
    scope = _ACTIVE_SCRIPT_LIFELINE_SCOPE.get()
    if scope is not None:
        scope.retain(fd, pgid)
        return
    global _STANDALONE_ATEXIT_REGISTERED
    entry = _RetainedScriptLifeline(fd=fd, pgid=pgid)
    with _STANDALONE_LIFELINES_LOCK:
        if not _STANDALONE_ATEXIT_REGISTERED:
            atexit.register(_cleanup_standalone_lifelines)
            _STANDALONE_ATEXIT_REGISTERED = True
        alive = [item for item in _STANDALONE_LIFELINES if not item.close_if_dead()]
        if not entry.close_if_dead():
            alive.append(entry)
        _STANDALONE_LIFELINES[:] = alive


@contextlib.contextmanager
def script_lifeline_scope() -> Iterator[None]:
    """Keep background processes started by script steps alive until run exit."""
    if _ACTIVE_SCRIPT_LIFELINE_SCOPE.get() is not None:
        yield
        return
    scope = _ScriptLifelineScope()
    token = _ACTIVE_SCRIPT_LIFELINE_SCOPE.set(scope)
    try:
        yield
    finally:
        _ACTIVE_SCRIPT_LIFELINE_SCOPE.reset(token)
        scope.close()


class _PosixCustodianPipes:
    """File descriptors pairing the engine with a POSIX script custodian."""

    def __init__(self) -> None:
        self.lifeline_r: int | None
        self.lifeline_w: int | None
        self.status_r: int | None
        self.status_w: int | None
        self.script_pgid: int | None = None

        lifeline_r, lifeline_w = os.pipe()
        try:
            status_r, status_w = os.pipe()
        except BaseException:
            os.close(lifeline_r)
            os.close(lifeline_w)
            raise
        self.lifeline_r = lifeline_r
        self.lifeline_w = lifeline_w
        self.status_r = status_r
        self.status_w = status_w

    def _close_attr(self, attr: str) -> None:
        fd: int | None = getattr(self, attr)
        if fd is not None:
            setattr(self, attr, None)
            with contextlib.suppress(OSError):
                os.close(fd)

    def close_child_ends(self) -> None:
        self._close_attr("lifeline_r")
        self._close_attr("status_w")

    def close_status_read(self) -> None:
        self._close_attr("status_r")

    def close_lifeline(self) -> None:
        self._close_attr("lifeline_w")

    def finish_after_step(self) -> None:
        """Close per-step pipes, retaining ``lifeline_w`` only if background jobs remain."""
        self.close_child_ends()
        self.close_status_read()
        if self.lifeline_w is None:
            return
        if self.script_pgid is not None and _is_process_group_alive(self.script_pgid):
            fd = self.lifeline_w
            self.lifeline_w = None
            _retain_script_lifeline(fd, self.script_pgid)
        else:
            self.close_lifeline()

    def close_all(self) -> None:
        self.close_child_ends()
        self.close_status_read()
        self.close_lifeline()


async def _read_status_pipe(loop: asyncio.AbstractEventLoop, pipes: _PosixCustodianPipes) -> bytes:
    """Read the POSIX custodian's startup status message until pipe EOF."""
    fd = pipes.status_r
    if fd is None:
        return b""
    os.set_blocking(fd, False)
    chunks: list[bytes] = []
    done: asyncio.Future[bytes] = loop.create_future()

    def _on_readable() -> None:
        while True:
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                return
            except OSError as exc:
                loop.remove_reader(fd)
                if not done.done():
                    done.set_exception(exc)
                return
            if not chunk:
                loop.remove_reader(fd)
                if not done.done():
                    done.set_result(b"".join(chunks))
                return
            chunks.append(chunk)

    loop.add_reader(fd, _on_readable)
    try:
        return await done
    finally:
        with contextlib.suppress(Exception):
            loop.remove_reader(fd)
        pipes.close_status_read()


def _raise_custodian_exec_error(
    status_bytes: bytes, rendered_command: str, agent_name: str
) -> NoReturn:
    """Translate an exec failure reported by the POSIX custodian into ExecutionError."""
    parts = status_bytes.split(b"\0", 3)
    try:
        err_num = int(parts[1].decode("ascii")) if len(parts) > 1 else errno.ENOEXEC
    except ValueError:
        err_num = errno.ENOEXEC
    strerror = (
        parts[2].decode("utf-8", errors="surrogateescape") if len(parts) > 2 else "exec failed"
    )
    filename = (
        parts[3].decode("utf-8", errors="surrogateescape")
        if len(parts) > 3 and parts[3]
        else rendered_command
    )
    exc = OSError(err_num, strerror, filename)
    if isinstance(exc, FileNotFoundError):
        raise ExecutionError(
            f"Script '{agent_name}': command not found: '{rendered_command}'",
            agent_name=agent_name,
            suggestion=f"Ensure '{rendered_command}' is installed and in PATH",
        ) from exc
    raise ExecutionError(
        f"Script '{agent_name}' failed to start: {exc}",
        agent_name=agent_name,
    ) from exc


def _verbose_log(message: str, style: str = "dim") -> None:
    """Log a verbose message via the CLI run module.

    Uses a deferred import to avoid a circular import between executor.script
    and cli.run (cli.run imports WorkflowEngine which imports executor modules).
    """
    from conductor.cli.run import verbose_log

    verbose_log(message, style)


if TYPE_CHECKING:
    from collections.abc import Iterator

    from conductor.config.schema import AgentDef


@dataclass
class ScriptOutput:
    """Result of a script step execution.

    Attributes:
        stdout: Captured standard output as text.
        stderr: Captured standard error as text.
        exit_code: Process exit code.
    """

    stdout: str
    stderr: str
    exit_code: int


class ScriptExecutor:
    """Executes script steps via asyncio subprocess.

    Handles command/args template rendering, environment merging,
    working directory, timeout enforcement, and output capture.

    Example:
        >>> executor = ScriptExecutor()
        >>> output = await executor.execute(agent, context)
        >>> print(output.stdout, output.exit_code)
    """

    def __init__(self) -> None:
        """Initialize the ScriptExecutor with a template renderer."""
        self.renderer = TemplateRenderer()

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
    ) -> ScriptOutput:
        """Execute a script step.

        Renders command/args with Jinja2, spawns subprocess, captures output.

        Args:
            agent: Agent definition with type="script".
            context: Workflow context for template rendering.

        Returns:
            ScriptOutput with stdout, stderr, and exit_code.

        Raises:
            ExecutionError: If the script times out or cannot be started.
        """
        # Render command and args with Jinja2
        # command is guaranteed non-None by the model validator when type="script"
        assert agent.command is not None
        rendered_command = self.renderer.render(agent.command, context)
        rendered_args = [self.renderer.render(arg, context) for arg in agent.args]
        rendered_working_dir = (
            self.renderer.render(agent.working_dir, context) if agent.working_dir else None
        )

        # Build environment (merge os.environ + agent.env)
        # Note: ${VAR:-default} patterns in agent.env are already resolved
        # by the config loader during YAML parsing.
        # Always set PYTHONUTF8=1 so child Python processes use UTF-8 encoding
        # instead of the system default (cp1252 on Windows), preventing garbled
        # Unicode characters in script output.
        base_env = {**os.environ, "PYTHONUTF8": "1"}
        env = {**base_env, **agent.env} if agent.env else base_env

        _verbose_log(f"  Script: {rendered_command} {' '.join(rendered_args)}")

        # Retain the public transport so cleanup can close inherited pipes even
        # if a descendant does not exit when the script is stopped.
        loop = asyncio.get_running_loop()
        if os.name == "posix":
            _prune_active_lifelines()
        completed_normally = False
        custodian_pipes = _PosixCustodianPipes() if os.name == "posix" else None
        try:
            try:
                if custodian_pipes is not None:
                    assert custodian_pipes.lifeline_r is not None
                    assert custodian_pipes.status_w is not None
                    transport, protocol = await loop.subprocess_exec(
                        lambda: asyncio.subprocess.SubprocessStreamProtocol(
                            limit=64 * 1024, loop=loop
                        ),
                        os.path.abspath(sys.executable),
                        "-E",
                        "-S",
                        "-c",
                        _POSIX_CUSTODIAN_PROGRAM,
                        str(custodian_pipes.lifeline_r),
                        str(custodian_pipes.status_w),
                        rendered_command,
                        *rendered_args,
                        stdin=None,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=rendered_working_dir,
                        env=env,
                        start_new_session=True,
                        pass_fds=(custodian_pipes.lifeline_r, custodian_pipes.status_w),
                    )
                    custodian_pipes.close_child_ends()
                else:
                    transport, protocol = await loop.subprocess_exec(
                        lambda: asyncio.subprocess.SubprocessStreamProtocol(
                            limit=64 * 1024, loop=loop
                        ),
                        rendered_command,
                        *rendered_args,
                        stdin=None,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=rendered_working_dir,
                        env=env,
                    )
                process = asyncio.subprocess.Process(transport, protocol, loop)
            except FileNotFoundError as exc:
                raise ExecutionError(
                    f"Script '{agent.name}': command not found: '{rendered_command}'",
                    agent_name=agent.name,
                    suggestion=f"Ensure '{rendered_command}' is installed and in PATH",
                ) from exc
            except OSError as e:
                raise ExecutionError(
                    f"Script '{agent.name}' failed to start: {e}",
                    agent_name=agent.name,
                ) from e

            # Wait with optional per-script timeout
            timeout = agent.timeout
            try:
                async with asyncio.timeout(timeout):
                    if custodian_pipes is not None:
                        status_bytes = await _read_status_pipe(loop, custodian_pipes)
                        if status_bytes.startswith(b"ERR\0"):
                            await self._kill_and_reap(process, transport, custodian_pipes)
                            _raise_custodian_exec_error(status_bytes, rendered_command, agent.name)
                        if status_bytes.startswith(b"PID\0"):
                            custodian_pipes.script_pgid = int(
                                status_bytes.split(b"\0", 1)[1].decode("ascii")
                            )
                    stdout_bytes, stderr_bytes = await process.communicate()
                    completed_normally = True
            except TimeoutError:
                await self._kill_and_reap(process, transport, custodian_pipes)
                raise ExecutionError(
                    f"Script '{agent.name}' timed out after {timeout}s",
                    agent_name=agent.name,
                ) from None
            except asyncio.CancelledError:
                await self._kill_and_reap(process, transport, custodian_pipes)
                raise
        finally:
            if custodian_pipes is not None:
                if completed_normally:
                    custodian_pipes.finish_after_step()
                else:
                    custodian_pipes.close_all()

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")

        if stderr_text:
            _verbose_log(f"  Script stderr: {stderr_text.strip()}")

        # IMPORTANT: process.returncode is guaranteed non-None after communicate().
        # Do NOT use `process.returncode or 0` — 0 is falsy in Python.
        assert process.returncode is not None
        return ScriptOutput(
            stdout=stdout_text,
            stderr=stderr_text,
            exit_code=process.returncode,
        )

    @staticmethod
    async def _kill_and_reap(
        process: asyncio.subprocess.Process,
        transport: asyncio.SubprocessTransport,
        custodian_pipes: _PosixCustodianPipes | None = None,
    ) -> None:
        try:
            if custodian_pipes is not None:
                # Closing the lifeline first notifies the POSIX custodian to
                # SIGKILL the script process group and exit before we force-kill
                # the custodian's own group as a fallback.
                custodian_pipes.close_lifeline()
                custodian_pipes.close_status_read()
            if os.name == "posix":
                # The group may outlive its leader, so signal it even if the
                # direct process has already exited.
                if custodian_pipes is not None and custodian_pipes.script_pgid is not None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(custodian_pipes.script_pgid, signal.SIGKILL)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            elif os.name == "nt" and process.returncode is None:
                await _kill_windows_process_tree(process.pid)
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            # Descendants outside the group (or an exited Windows leader) can
            # still leave inherited handles open. Never wait indefinitely for EOF.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.communicate(), timeout=_PIPE_DRAIN_TIMEOUT_SECONDS)
        finally:
            transport.close()


async def _kill_windows_process_tree(pid: int) -> None:
    # Windows termination of a single process does not signal its children.
    # taskkill is best-effort; the caller still kills the direct process and
    # closes its pipes if the helper is unavailable or the tree has changed.
    system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    with contextlib.suppress(OSError):
        helper = await asyncio.create_subprocess_exec(
            os.path.join(system_root, "System32", "taskkill.exe"),
            "/PID",
            str(pid),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(helper.wait(), timeout=_WINDOWS_TREE_KILL_TIMEOUT_SECONDS)
        finally:
            if helper.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    helper.kill()
