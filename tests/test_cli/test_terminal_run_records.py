"""Regression coverage for persistent workflow outcomes."""

from __future__ import annotations

import json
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
