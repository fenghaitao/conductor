"""Persist a workflow's terminal outcome separately from its replay event log."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from conductor.engine.checkpoint import _conductor_run_dir, _make_json_serializable

if TYPE_CHECKING:
    from conductor.engine.event_log import EventLogSubscriber
    from conductor.engine.workflow import WorkflowEngine

logger = logging.getLogger(__name__)
_RUN_ID = re.compile(r"[0-9a-fA-F]{1,32}")


def terminal_records_dir(run_dir: Path | None = None) -> Path:
    """Use the same project-scoped runtime directory as event logs."""
    return (run_dir if run_dir is not None else _conductor_run_dir()) / "terminal"


def read_terminal_record(run_id: str, *, run_dir: Path | None = None) -> dict[str, Any] | None:
    """Read a completed attempt by ID; ignore missing or malformed records."""
    if not _RUN_ID.fullmatch(run_id):
        return None
    path = terminal_records_dir(run_dir) / f"{run_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            isinstance(data, dict)
            and data.get("run_id") == run_id
            and data.get("schema_version") == 1
            and data.get("status") in ("completed", "failed")
            and isinstance(data.get("started_at"), str)
            and isinstance(data.get("ended_at"), str)
            and isinstance(data.get("workflow"), str)
        ):
            return data
    except (OSError, ValueError):
        logger.debug("Could not read terminal record %s", path, exc_info=True)
    return None


def read_terminal_records(*, run_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return readable terminal records, newest start first."""
    records = []
    for path in terminal_records_dir(run_dir).glob("*.json"):
        record = read_terminal_record(path.stem, run_dir=run_dir)
        if record is not None:
            records.append(record)
    records.sort(key=lambda record: record["started_at"], reverse=True)
    return records


def write_terminal_record(record: dict[str, Any]) -> None:
    """Atomically replace the record for this run, even after a resume."""
    run_id = record["run_id"]
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid terminal record run ID")
    directory = terminal_records_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{run_id}.json"
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, delete=False
        ) as handle:
            temp_path = Path(handle.name)
            json.dump(_make_json_serializable(record), handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def record_terminal_run(
    *,
    subscriber: EventLogSubscriber | None,
    workflow_path: Path | None,
    workflow_name: str,
    started_at: float,
    output: dict[str, Any],
    error: BaseException | None,
    engine: WorkflowEngine | None,
    metadata: dict[str, Any],
) -> None:
    """Best-effort diagnostic write; never mask the workflow's outcome."""
    if subscriber is None or workflow_path is None:
        return
    try:
        resolved_path = str(workflow_path.resolve())
        previous = read_terminal_record(subscriber.run_id) or {}
        if previous.get("workflow_path") != resolved_path:
            # Only a resume of the same workflow continues an earlier record.
            # A different workflow reusing the ID (e.g. an inherited
            # ``CONDUCTOR_RUN_ID``) must not inherit its start time or metadata.
            previous = {}
        attempt_start = datetime.fromtimestamp(started_at, tz=UTC).isoformat()
        first_start = previous.get("started_at") or attempt_start
        ended_at = datetime.now(UTC)
        try:
            usage = (engine.get_execution_summary().get("usage") or {}) if engine else {}
        except Exception:
            logger.debug("Could not obtain terminal run usage", exc_info=True)
            usage = {}
        prior_metadata = previous.get("metadata")
        merged_metadata = dict(prior_metadata) if isinstance(prior_metadata, dict) else {}
        merged_metadata.update(metadata)
        agents = usage.get("agents")
        unpriced_agent_count = sum(
            1
            for agent in (agents if isinstance(agents, list) else [])
            if isinstance(agent, dict) and agent.get("cost_usd") is None
        )
        duration = (ended_at - datetime.fromisoformat(first_start)).total_seconds()
        write_terminal_record(
            {
                "schema_version": 1,
                "run_id": subscriber.run_id,
                "workflow": workflow_name,
                "workflow_path": resolved_path,
                "started_at": first_start,
                "attempt_started_at": attempt_start,
                "ended_at": ended_at.isoformat(),
                "duration_seconds": duration,
                "status": "failed" if error is not None else "completed",
                "output": output,
                "error_type": type(error).__name__ if error is not None else None,
                "error_message": str(error) if error is not None else None,
                "total_tokens": usage.get("total_tokens"),
                "total_cost_usd": usage.get("total_cost_usd"),
                "unpriced_agent_count": unpriced_agent_count,
                "log_file": str(subscriber.path.resolve()),
                "bg_stderr_log": os.environ.get("CONDUCTOR_BG_STDERR_LOG"),
                "bg_stdout_log": os.environ.get("CONDUCTOR_BG_STDOUT_LOG"),
                "metadata": merged_metadata,
            }
        )
    except Exception:
        logger.warning("Failed to persist terminal run record", exc_info=True)
