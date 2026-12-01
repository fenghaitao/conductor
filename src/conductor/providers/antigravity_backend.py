"""Explicit Antigravity CLI inference routing; never infer a backend from login state.

Supports two backends selected via ``CONDUCTOR_ANTIGRAVITY_BACKEND`` (or the
explicit ``backend=`` parameter on :class:`AntigravityProvider`):

* ``native`` (default): uses ``agy``'s built-in subscription / auth directly.
* ``cth``: routes ``agy`` through the local ``agent-providers`` CTH Gemini
  gateway (matching ``agy_cth.sh`` / ``launch.py agy-cth``), injecting
  ``AGY_LLM_GATEWAY_*`` into each spawned ``agy`` subprocess while keeping
  service keys out of checkpoints, logs, and event payloads.
"""

from __future__ import annotations

import http.client
import json
import os
import shlex
import socket
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from conductor.exceptions import ProviderError

BACKEND_ENV: Final[str] = "CONDUCTOR_ANTIGRAVITY_BACKEND"
BACKENDS: Final[tuple[str, ...]] = ("native", "cth")

NATIVE_DEFAULT_MODEL: Final[str] = "gemini-3.8-flash"
NATIVE_EFFORTS: Final[tuple[str, ...]] = ("low", "medium", "high", "xhigh")

# Mirrors agent-providers/launch.py (AGY_CTH_*).
CTH_EFFORTS: Final[tuple[str, ...]] = ("low", "medium", "high")
CTH_BASE_MODELS: Final[tuple[str, ...]] = ("gemini-4-argon", "gemini-3.8-flash")
CTH_MODELS: Final[tuple[str, ...]] = tuple(
    f"{model}-{effort}" for model in CTH_BASE_MODELS for effort in CTH_EFFORTS
)
CTH_DEFAULT_MODEL: Final[str] = "gemini-4-argon"
CTH_DEFAULT_EFFORT: Final[str] = "high"
CTH_DEFAULT_PORT: Final[str] = "4100"
CTH_WIRE_PROTOCOL: Final[str] = "openai"

CTH_SERVICE_PORT_ENV: Final[str] = "CTH_SERVICE_PORT"
CTH_SERVICE_KEY_ENV: Final[str] = "CTH_SERVICE_KEY"
CTH_SERVICE_KEY_FILE_ENV: Final[str] = "CTH_SERVICE_KEY_FILE"
CTH_SERVICE_PID_FILE_ENV: Final[str] = "CTH_SERVICE_PID_FILE"
CTH_SERVICE_START_TIMEOUT_ENV: Final[str] = "CTH_SERVICE_START_TIMEOUT"
CTH_AGY_MODELS_ENV: Final[str] = "CTH_AGY_MODELS"
CTH_AGY_MODEL_ENV: Final[str] = "CTH_AGY_MODEL"
AGENT_PROVIDERS_ROOT_ENV: Final[str] = "AGENT_PROVIDERS_ROOT"

# Public variables that control Antigravity backend selection and routing.
ROUTE_VARIABLES: Final[tuple[str, ...]] = (
    BACKEND_ENV,
    AGENT_PROVIDERS_ROOT_ENV,
    CTH_SERVICE_PORT_ENV,
    CTH_SERVICE_KEY_FILE_ENV,
    CTH_SERVICE_KEY_ENV,
    CTH_SERVICE_PID_FILE_ENV,
    CTH_AGY_MODELS_ENV,
    CTH_AGY_MODEL_ENV,
)


def resolve_backend(value: str | None = None, env: Mapping[str, str] | None = None) -> str:
    """Resolve the Antigravity backend; ``native`` remains the default."""
    source_env = os.environ if env is None else env
    raw = value if value is not None else source_env.get(BACKEND_ENV, "native")
    backend = raw.strip() if isinstance(raw, str) else raw
    if not backend:
        backend = "native"
    if backend not in BACKENDS:
        raise ProviderError(
            f"Unknown Antigravity backend {backend!r}; use {', '.join(BACKENDS)}.",
            suggestion=f"Set {BACKEND_ENV} to one of: {', '.join(BACKENDS)}.",
        )
    return backend


def backend_label(backend: str) -> str:
    """Return a human-readable label for ``backend``."""
    return "CTH Gemini" if backend == "cth" else "native Antigravity"


def supported_efforts(backend: str) -> tuple[str, ...]:
    """Return the effort levels accepted by ``backend``."""
    return CTH_EFFORTS if backend == "cth" else NATIVE_EFFORTS


def default_model(backend: str, env: Mapping[str, str] | None = None) -> str:
    """Return the default model for ``backend`` when neither workflow nor agent names one."""
    if backend == "cth":
        source_env = os.environ if env is None else env
        override = (source_env.get(CTH_AGY_MODEL_ENV) or "").strip()
        return override or CTH_DEFAULT_MODEL
    return NATIVE_DEFAULT_MODEL


def default_effort(backend: str) -> str | None:
    """Return the fallback effort for bare model IDs under ``backend``.

    Under CTH, ``agy`` lists ``<model>-low``, ``<model>-medium``, and
    ``<model>-high``. A bare model ID without ``--effort`` resolves to its first
    listed variant (``low``), so default to ``high`` to match ``agy_cth``.
    """
    return CTH_DEFAULT_EFFORT if backend == "cth" else None


def split_model_effort_suffix(
    model_name: str,
    efforts: tuple[str, ...] = NATIVE_EFFORTS,
) -> tuple[str, str | None]:
    """Split an effort suffix (e.g. ``-high``) from ``model_name`` if present."""
    for effort in sorted(efforts, key=lambda item: len(item), reverse=True):
        suffix = f"-{effort}"
        if model_name.endswith(suffix) and len(model_name) > len(suffix):
            return model_name[: -len(suffix)], effort
    return model_name, None


def _validate_port(raw: str, name: str) -> str:
    port = raw.strip()
    if not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ProviderError(f"{name} must be a port number from 1 to 65535.")
    return port


def _state_directory(env: Mapping[str, str], name: str = "cth") -> Path:
    """Return the ``agent-providers`` local state directory for ``name``."""
    if os.name == "nt":
        base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = env.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base).expanduser().resolve() / "agent-providers" / name


def _process_start_time(pid: int) -> int | None:
    """Return the Linux kernel process start time (clock ticks), or ``None``."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _is_live_service_record(record: Mapping[str, Any]) -> bool:
    """Verify a PID record describes a currently live, ready CTH service."""
    pid = record.get("pid")
    start_time = record.get("start_time")
    port = record.get("port")
    if not (
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 0
        and isinstance(start_time, int)
        and not isinstance(start_time, bool)
        and isinstance(port, int)
        and not isinstance(port, bool)
        and 1 <= port <= 65535
    ):
        return False
    if record.get("ready") is False:
        return False
    return _process_start_time(pid) == start_time


def _pid_file_path(env: Mapping[str, str]) -> Path:
    explicit = (env.get(CTH_SERVICE_PID_FILE_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    return _state_directory(env, "cth") / f"service-{socket.gethostname()}.pid"


def _read_live_service_record(env: Mapping[str, str]) -> dict[str, Any] | None:
    """Read the running CTH service's PID record, or return ``None`` if stopped."""
    path = _pid_file_path(env)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not _is_live_service_record(data):
        return None
    return data


def _resolve_key_file(
    env: Mapping[str, str],
    record: Mapping[str, Any] | None,
) -> str | None:
    """Resolve the public path to the CTH service key file (never its contents)."""
    explicit = (env.get(CTH_SERVICE_KEY_FILE_ENV) or "").strip()
    if explicit:
        return str(Path(explicit).expanduser().resolve())

    if record is not None:
        rec_key_file = record.get("key_file")
        if isinstance(rec_key_file, str) and rec_key_file.strip():
            return str(Path(rec_key_file).expanduser().resolve())

    state_key = _state_directory(env, "cth") / "service-key"
    if state_key.is_file():
        return str(state_key)

    root_str = (env.get(AGENT_PROVIDERS_ROOT_ENV) or "").strip()
    if root_str:
        legacy_key = Path(root_str).expanduser().resolve() / ".cth-service-key"
        if legacy_key.is_file():
            return str(legacy_key)

    return None


def backend_settings(backend: str, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return public, checkpoint-safe routing settings (never credentials)."""
    resolved = resolve_backend(backend, env=env)
    if resolved == "native":
        return {"backend": "native"}

    source_env = os.environ if env is None else env
    record = _read_live_service_record(source_env)

    explicit_port = (source_env.get(CTH_SERVICE_PORT_ENV) or "").strip()
    if explicit_port:
        port = _validate_port(explicit_port, CTH_SERVICE_PORT_ENV)
    elif record is not None:
        port = _validate_port(str(record["port"]), "CTH service PID record port")
    else:
        port = CTH_DEFAULT_PORT

    raw_models = (source_env.get(CTH_AGY_MODELS_ENV) or "").strip()
    models = raw_models or ",".join(CTH_MODELS)
    key_file = _resolve_key_file(source_env, record)

    return {
        "backend": "cth",
        "gateway_url": f"http://127.0.0.1:{port}",
        "port": port,
        "wire_protocol": CTH_WIRE_PROTOCOL,
        "models": models,
        "key_file": key_file,
    }


def validate_saved_settings(settings: Any) -> dict[str, Any]:
    """Validate and normalize a checkpointed ``backend_settings`` mapping."""
    if not isinstance(settings, Mapping):
        raise ProviderError("Invalid Antigravity checkpoint backend settings")

    raw_backend = settings.get("backend")
    if not isinstance(raw_backend, str):
        raise ProviderError("Invalid Antigravity checkpoint backend settings")
    backend = resolve_backend(raw_backend)

    if backend == "native":
        if dict(settings) != {"backend": "native"}:
            raise ProviderError("Invalid saved native Antigravity backend settings")
        return {"backend": "native"}

    port_raw = settings.get("port")
    gateway_url = settings.get("gateway_url")
    wire_protocol = settings.get("wire_protocol")
    models = settings.get("models")
    key_file = settings.get("key_file")

    if not isinstance(port_raw, str):
        raise ProviderError("Invalid saved CTH Antigravity backend port")
    port = _validate_port(port_raw, "saved CTH service port")

    expected_url = f"http://127.0.0.1:{port}"
    if not isinstance(gateway_url, str) or gateway_url != expected_url:
        raise ProviderError("Invalid saved CTH Antigravity gateway_url")
    if not isinstance(wire_protocol, str) or not wire_protocol.strip():
        raise ProviderError("Invalid saved CTH Antigravity wire_protocol")
    if not isinstance(models, str) or not models.strip():
        raise ProviderError("Invalid saved CTH Antigravity models list")
    if key_file is not None and not isinstance(key_file, str):
        raise ProviderError("Invalid saved CTH Antigravity key_file")

    return {
        "backend": "cth",
        "gateway_url": gateway_url,
        "port": port,
        "wire_protocol": wire_protocol.strip(),
        "models": models.strip(),
        "key_file": key_file,
    }


def _read_cth_service_key(settings: Mapping[str, Any], env: Mapping[str, str]) -> str:
    """Resolve the CTH service bearer key from env or key file (never serialized)."""
    explicit = (env.get(CTH_SERVICE_KEY_ENV) or "").strip()
    if explicit:
        return explicit

    key_file = settings.get("key_file")
    if not key_file:
        # Check live state in case the service started after settings were created.
        record = _read_live_service_record(env)
        key_file = _resolve_key_file(env, record)

    if not key_file:
        raise ProviderError(
            f"CTH Antigravity backend requires {CTH_SERVICE_KEY_ENV} or a CTH service key file "
            f"({CTH_SERVICE_KEY_FILE_ENV}, a running CTH service, or {AGENT_PROVIDERS_ROOT_ENV}).",
            suggestion=(
                "Start agent-providers' `cth/service/cth_service.sh` (or run `agy_cth` once), "
                f"or set {AGENT_PROVIDERS_ROOT_ENV} so Conductor can start the CTH service."
            ),
        )

    try:
        key = Path(key_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ProviderError(
            f"Cannot read the CTH service key {key_file}: {exc.strerror or exc}.",
            suggestion=(
                "Start agent-providers' `cth/service/cth_service.sh` (or set "
                f"{AGENT_PROVIDERS_ROOT_ENV}) and retry."
            ),
        ) from exc

    if not key:
        raise ProviderError(
            f"The CTH service key file {key_file} is empty.",
            suggestion="Restart `cth/service/cth_service.sh` to regenerate the service key.",
        )
    return key


def backend_environment(
    settings: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the subprocess environment for ``agy`` from public ``settings``.

    Secrets (``AGY_LLM_GATEWAY_API_KEY`` / ``CTH_SERVICE_KEY``) exist only in
    the returned child environment and are never stored in ``settings``.
    """
    validated = validate_saved_settings(settings)
    base_env = dict(os.environ if env is None else env)
    if validated["backend"] == "native":
        return base_env

    key = _read_cth_service_key(validated, base_env)

    # Inherited settings for another gateway (headers, CA, tiers) do not apply.
    for name in [k for k in base_env if k.startswith("AGY_LLM_GATEWAY_")]:
        del base_env[name]

    base_env.update(
        {
            "AGY_LLM_GATEWAY_URL": validated["gateway_url"],
            "AGY_LLM_GATEWAY_API_KEY": key,
            "AGY_LLM_GATEWAY_WIRE_PROTOCOL": validated["wire_protocol"],
            "AGY_LLM_GATEWAY_MODELS": validated["models"],
        }
    )
    return base_env


def _probe_loopback(port: int, path: str, key: str | None = None) -> int | None:
    """Issue a direct loopback GET without proxies; return HTTP status or ``None``."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
    try:
        headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        resp.read(4096)
        return resp.status
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def _check_cth_gateway_health(port: int, key: str | None) -> bool:
    """Return ``True`` when the CTH gateway on ``port`` is ready with ``key``.

    Raises:
        ProviderError: If the gateway is reachable but rejects ``key``.
    """
    if key is not None:
        status = _probe_loopback(port, "/health/ready", key=key)
        if status == 200:
            return True
        if status in (401, 403):
            raise ProviderError(
                f"CTH gateway on port {port} rejected the service key.",
                suggestion=(
                    f"Check {CTH_SERVICE_KEY_ENV} / {CTH_SERVICE_KEY_FILE_ENV} or restart "
                    "`cth/service/cth_service.sh`."
                ),
            )
        if status == 404:
            # Older foreground CTH services expose only /health.
            return _probe_loopback(port, "/health") == 200
        return False

    return _probe_loopback(port, "/health") == 200


def _start_timeout(env: Mapping[str, str]) -> float:
    raw = (env.get(CTH_SERVICE_START_TIMEOUT_ENV) or "").strip()
    if not raw:
        return 250.0
    try:
        val = float(raw)
    except ValueError as exc:
        raise ProviderError(f"{CTH_SERVICE_START_TIMEOUT_ENV} must be a positive number.") from exc
    if val <= 0:
        raise ProviderError(f"{CTH_SERVICE_START_TIMEOUT_ENV} must be a positive number.")
    return val


def _auto_start_cth_service(env: Mapping[str, str]) -> dict[str, Any] | None:
    """Start the CTH service via ``AGENT_PROVIDERS_ROOT/launch.py`` if available.

    Sources ``cth/cth_env.sh`` in a subshell so ``autobots`` is available on
    ``PATH`` without mutating Conductor's process environment. Never prints the
    service key to stdout — only the public ``port`` and ``key_file`` metadata.
    """
    root_str = (env.get(AGENT_PROVIDERS_ROOT_ENV) or "").strip()
    if not root_str:
        return None

    root = Path(root_str).expanduser().resolve()
    launch_py = root / "launch.py"
    if not launch_py.is_file():
        raise ProviderError(
            f"{AGENT_PROVIDERS_ROOT_ENV}={root} does not contain launch.py.",
            suggestion=f"Point {AGENT_PROVIDERS_ROOT_ENV} at your agent-providers checkout.",
        )

    cth_env_sh = root / "cth" / "cth_env.sh"
    py_snippet = (
        "import json, os, sys; "
        f"sys.path.insert(0, {str(root)!r}); "
        "import launch; "
        "record, _url, _key = launch.ensure_cth_service(dict(os.environ)); "
        "print(json.dumps({'port': record.get('port'), 'key_file': record.get('key_file')}))"
    )
    timeout = _start_timeout(env)

    child_env = dict(env)
    if cth_env_sh.is_file() and os.name != "nt":
        shell_cmd = (
            f"source {shlex.quote(str(cth_env_sh))} && "
            "cth_load_optional_env && "
            f"exec {shlex.quote(sys.executable)} -c {shlex.quote(py_snippet)}"
        )
        cmd = ["bash", "-euo", "pipefail", "-c", shell_cmd]
    else:
        cmd = [sys.executable, "-c", py_snippet]

    try:
        proc = subprocess.run(
            cmd,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(
            f"Timed out starting the CTH service via {launch_py} after {timeout:.0f}s.",
            suggestion="Check the CTH service log in ~/.local/state/agent-providers/cth/.",
        ) from exc
    except OSError as exc:
        raise ProviderError(
            f"Failed to launch CTH service starter from {root}: {exc}",
            suggestion="Start `cth/service/cth_service.sh` manually and retry.",
        ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ProviderError(
            f"Failed to start CTH service via {root}: {detail or f'exit code {proc.returncode}'}",
            suggestion=(
                "Run `cth/setup/setup_cth.sh` or start `cth/service/cth_service.sh` manually, "
                "then retry."
            ),
        )

    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise ProviderError("CTH service starter returned no metadata.")
    try:
        parsed = json.loads(lines[-1])
    except ValueError as exc:
        raise ProviderError(
            f"CTH service starter returned invalid metadata: {lines[-1][:200]!r}"
        ) from exc
    if not isinstance(parsed, dict):
        raise ProviderError("CTH service starter returned unexpected metadata shape.")
    return parsed


def ensure_cth_service_ready(
    settings: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Ensure the CTH gateway is running and reachable, auto-starting if configured.

    Returns validated public settings (potentially updated with the port and
    ``key_file`` discovered from an auto-started service). Never includes secret
    values.
    """
    validated = validate_saved_settings(settings)
    if validated["backend"] == "native":
        return validated

    source_env = os.environ if env is None else env
    port = int(validated["port"])

    # Fast path: check if the configured gateway is already healthy.
    existing_key: str | None = None
    try:
        existing_key = _read_cth_service_key(validated, source_env)
    except ProviderError:
        existing_key = None

    if existing_key is not None and _check_cth_gateway_health(port, existing_key):
        return validated

    # Slow path: attempt to auto-start via AGENT_PROVIDERS_ROOT if configured.
    started = _auto_start_cth_service(source_env)
    if started is not None:
        updated = dict(validated)
        started_port = started.get("port")
        if isinstance(started_port, int) and not isinstance(started_port, bool):
            port_str = _validate_port(str(started_port), "started CTH service port")
            updated["port"] = port_str
            updated["gateway_url"] = f"http://127.0.0.1:{port_str}"
            port = int(port_str)
        started_key_file = started.get("key_file")
        if isinstance(started_key_file, str) and started_key_file.strip():
            updated["key_file"] = str(Path(started_key_file).expanduser().resolve())
        updated = validate_saved_settings(updated)
        key = _read_cth_service_key(updated, source_env)
        if _check_cth_gateway_health(port, key):
            return updated
        raise ProviderError(
            f"CTH gateway started but is not responding on http://127.0.0.1:{port}.",
            suggestion="Inspect the CTH service log in ~/.local/state/agent-providers/cth/.",
        )

    # Not running and no AGENT_PROVIDERS_ROOT available to start it.
    if existing_key is None:
        # Emit the clear missing-key error.
        _read_cth_service_key(validated, source_env)

    raise ProviderError(
        f"CTH gateway is not reachable at {validated['gateway_url']}.",
        suggestion=(
            "Start agent-providers' `cth/service/cth_service.sh` (or run `agy_cth` once), "
            f"or set {AGENT_PROVIDERS_ROOT_ENV} so Conductor can start the service automatically."
        ),
    )
