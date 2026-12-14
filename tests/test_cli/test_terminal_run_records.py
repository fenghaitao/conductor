"""Regression coverage for persistent workflow outcomes."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from conductor.cli.app import app
from conductor.cli.run import run_workflow_async
from conductor.engine.event_log import EventLogSubscriber
from conductor.engine.run_records import (
    read_terminal_record,
    read_terminal_records,
    record_terminal_run,
    terminal_records_dir,
    write_terminal_record,
)
from conductor.exceptions import WorkflowTerminated


@pytest.fixture(autouse=True)
def runtime_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CONDUCTOR_TMPDIR", str(tmp_path / "runtime"))
    monkeypatch.delenv("CONDUCTOR_RUN_ID", raising=False)


@pytest.mark.parametrize("status", ["success", "failed"])
async def test_run_records_terminal_outcome(tmp_path: Path, status: str) -> None:
    workflow = tmp_path / "wf.yaml"
    workflow.write_text(
        f"""workflow:
  name: terminal-test
  entry_point: done
agents:
  - name: done
    type: terminate
    status: {status}
    reason: example
    output_template:
      result: "example"
output: {{}}
""",
        encoding="utf-8",
    )
    if status == "failed":
        with pytest.raises(WorkflowTerminated):
            await run_workflow_async(
                workflow, {}, no_interactive=True, metadata={"campaign_id": "campaign-1"}
            )
    else:
        await run_workflow_async(
            workflow, {}, no_interactive=True, metadata={"campaign_id": "campaign-1"}
        )

    records = read_terminal_records()
    assert len(records) == 1
    record = records[0]
    assert record["status"] == ("completed" if status == "success" else "failed")
    assert record["workflow"] == "terminal-test"
    assert record["metadata"]["campaign_id"] == "campaign-1"
    assert record["output"]["result"] == "example"
    assert Path(record["log_file"]).exists()
    assert record["error_type"] == ("WorkflowTerminated" if status == "failed" else None)


def test_replacement_and_history_without_event_log(tmp_path: Path) -> None:
    subscriber = EventLogSubscriber("test")
    engine = MagicMock()
    engine.get_execution_summary.return_value = {
        "usage": {"total_tokens": 42, "total_cost_usd": 0.1}
    }
    args = {
        "subscriber": subscriber,
        "workflow_path": tmp_path / "wf.yaml",
        "workflow_name": "test",
        "started_at": time.time() - 10,
        "engine": engine,
    }
    try:
        record_terminal_run(
            **args, output={}, error=RuntimeError("broken"), metadata={"campaign_id": "one"}
        )
        first = read_terminal_record(subscriber.run_id)
        assert first is not None
        assert first["error_message"] == "broken"
        args["started_at"] = time.time()
        record_terminal_run(**args, output={"result": "ok"}, error=None, metadata={})
        record = read_terminal_record(subscriber.run_id)
        assert record is not None
        assert record["started_at"] == first["started_at"]
        assert record["metadata"] == {"campaign_id": "one"}
        assert record["output"] == {"result": "ok"}
        assert record["total_tokens"] == 42
        assert record["total_cost_usd"] == 0.1
        assert record["status"] == "completed"
        assert len(read_terminal_records()) == 1
    finally:
        subscriber.close()

    with patch("conductor.cli.pid.read_pid_files", return_value=[]):
        runner = CliRunner()
        # With the log present, the terminal record must not be duplicated.
        result = runner.invoke(app, ["list", "runs", "--recent", "10", "--json"])
        assert result.exit_code == 0, result.output
        assert len(json.loads(result.stdout)) == 1
        subscriber.path.unlink()
        # The terminal outcome remains queryable after losing the event log.
        result = runner.invoke(app, ["list", "runs", "--recent", "10", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)[0]["output"] == {"result": "ok"}


def test_invalid_records_are_ignored() -> None:
    directory = terminal_records_dir()
    directory.mkdir(parents=True)
    (directory / "deadbeef.json").write_text("{broken", encoding="utf-8")
    assert read_terminal_records() == []
    assert read_terminal_record("../outside") is None
    with pytest.raises(ValueError, match="Invalid terminal record"):
        write_terminal_record({"run_id": "../outside"})


def test_record_write_failure_is_nonfatal(tmp_path: Path) -> None:
    subscriber = EventLogSubscriber("test")
    try:
        with patch(
            "conductor.engine.run_records.write_terminal_record", side_effect=OSError("disk full")
        ):
            record_terminal_run(
                subscriber=subscriber,
                workflow_path=tmp_path / "wf.yaml",
                workflow_name="test",
                started_at=time.time(),
                output={},
                error=None,
                engine=None,
                metadata={},
            )
        assert read_terminal_record(subscriber.run_id) is None
    finally:
        subscriber.close()


def _write_record(run_id: str, *, ended_at: str) -> None:
    write_terminal_record(
        {
            "schema_version": 1,
            "run_id": run_id,
            "workflow": "wf",
            "started_at": "2026-12-14T00:00:00+00:00",
            "ended_at": ended_at,
            "status": "completed",
        }
    )


def _list_recent_json(pid_entries: list[dict[str, object]]) -> list[dict[str, object]]:
    with patch("conductor.cli.pid.read_pid_files", return_value=pid_entries):
        result = CliRunner().invoke(app, ["list", "runs", "--recent", "5", "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _pid_entry(run_id: str, started_at: str) -> dict[str, object]:
    return {
        "run_id": run_id,
        "pid": 1,
        "port": 8080,
        "workflow": "wf.yaml",
        "started_at": started_at,
    }


def test_finished_run_stays_visible_while_its_dashboard_is_open() -> None:
    # The bg child keeps its PID file until dashboard clients disconnect,
    # so the outcome must still be listed for scripts polling completion.
    _write_record("abcd1234", ended_at="2026-12-14T00:01:00+00:00")
    entries = _list_recent_json([_pid_entry("abcd1234", "2026-12-13T23:59:00+00:00")])
    statuses = [(e["run_id"], e["status"]) for e in entries]
    assert ("abcd1234", "running") in statuses
    assert ("abcd1234", "completed") in statuses


def test_resume_in_progress_supersedes_previous_outcome() -> None:
    _write_record("abcd1234", ended_at="2026-12-14T00:01:00+00:00")
    entries = _list_recent_json([_pid_entry("abcd1234", "2026-12-14T00:05:00+00:00")])
    assert [(e["run_id"], e["status"]) for e in entries] == [("abcd1234", "running")]


def test_inherited_run_id_is_consumed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONDUCTOR_RUN_ID", "abcdef01")
    parent = EventLogSubscriber("parent")
    try:
        assert parent.run_id == "abcdef01"
        # Subprocesses (e.g. a nested `conductor run` in a script step) must
        # not inherit the parent's run id.
        assert "CONDUCTOR_RUN_ID" not in os.environ
    finally:
        parent.close()


def test_record_for_other_workflow_does_not_inherit_start_or_metadata(tmp_path: Path) -> None:
    subscriber = EventLogSubscriber("test")
    common = {"subscriber": subscriber, "workflow_name": "test", "engine": None, "output": {}}
    try:
        record_terminal_run(
            **common,
            workflow_path=tmp_path / "other.yaml",
            started_at=time.time() - 100,
            error=None,
            metadata={"campaign_id": "other"},
        )
        record_terminal_run(
            **common,
            workflow_path=tmp_path / "wf.yaml",
            started_at=time.time(),
            error=None,
            metadata={},
        )
        record = read_terminal_record(subscriber.run_id)
        assert record is not None
        assert record["started_at"] == record["attempt_started_at"]
        assert record["metadata"] == {}
    finally:
        subscriber.close()


def test_unpriced_agent_count_comes_from_agent_costs(tmp_path: Path) -> None:
    subscriber = EventLogSubscriber("test")
    engine = MagicMock()
    engine.get_execution_summary.return_value = {
        "usage": {
            "total_tokens": 30,
            "total_cost_usd": 0.2,
            "agents": [
                {"agent_name": "a", "cost_usd": 0.2},
                {"agent_name": "b", "cost_usd": None},
                {"agent_name": "c", "cost_usd": None},
            ],
        }
    }
    try:
        record_terminal_run(
            subscriber=subscriber,
            workflow_path=tmp_path / "wf.yaml",
            workflow_name="test",
            started_at=time.time(),
            output={},
            error=None,
            engine=engine,
            metadata={},
        )
        record = read_terminal_record(subscriber.run_id)
        assert record is not None
        assert record["unpriced_agent_count"] == 2
    finally:
        subscriber.close()
