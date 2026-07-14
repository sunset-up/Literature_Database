import json
from datetime import UTC, datetime
from io import StringIO

import pytest

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem
from literature_pipeline.protocol.events import CleanTempDetails, CleanTempSummary, ItemRunSummary
from literature_pipeline.protocol.output import ProtocolOutput
from literature_pipeline.protocol.session import RunContext, TaskProtocolSession


def problem() -> ErrorProblem:
    return ErrorProblem(
        code=ErrorCode.INTERNAL_ERROR,
        message="Unexpected command failure.",
        suggestion="Inspect diagnostics.",
        retryable=False,
    )


def session(run_id: str = "run") -> tuple[TaskProtocolSession, StringIO]:
    stream = StringIO()
    writer = ProtocolOutput(stream).create_jsonl_writer(run_id)
    context = RunContext(run_id=run_id, started_at=datetime(2026, 1, 1, tzinfo=UTC))
    return TaskProtocolSession(writer, context), stream


def item_summary() -> ItemRunSummary:
    return ItemRunSummary(
        total=1,
        succeeded=0,
        succeeded_with_warnings=0,
        skipped=0,
        skipped_with_warnings=0,
        failed=1,
    )


def test_unexpected_failure_sequence_matches_lifecycle() -> None:
    lifecycle, stream = session("run-unexpected-example")
    lifecycle.start()
    lifecycle.start_item("ABCD2345")
    lifecycle.fail_run(problem())
    rows = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [row["event"] for row in rows] == ["run_started", "item_started", "run_failed"]
    assert [row["sequence"] for row in rows] == [1, 2, 3]
    assert {row["run_id"] for row in rows} == {"run-unexpected-example"}


def test_fail_before_start_auto_starts_once() -> None:
    lifecycle, stream = session()
    lifecycle.fail_run(problem())
    assert [json.loads(line)["event"] for line in stream.getvalue().splitlines()] == [
        "run_started",
        "run_failed",
    ]
    assert lifecycle.started and lifecycle.terminal_emitted


def test_writer_context_run_id_must_match() -> None:
    writer = ProtocolOutput(StringIO()).create_jsonl_writer("a")
    with pytest.raises(ValueError):
        TaskProtocolSession(writer, RunContext(run_id="b", started_at=datetime.now(UTC)))


def test_double_start_and_item_without_start_are_rejected() -> None:
    lifecycle, _ = session()
    with pytest.raises(RuntimeError):
        lifecycle.start_item("ABCD2345")
    lifecycle.start()
    with pytest.raises(RuntimeError):
        lifecycle.start()


def test_duplicate_active_and_item_terminal_are_rejected() -> None:
    lifecycle, _ = session()
    lifecycle.start()
    lifecycle.start_item("ABCD2345")
    with pytest.raises(RuntimeError):
        lifecycle.start_item("EFGH6789")
    lifecycle.succeed_item("ABCD2345", ())
    with pytest.raises(RuntimeError):
        lifecycle.fail_item("ABCD2345", problem())


def test_item_key_must_match_active_item() -> None:
    lifecycle, _ = session()
    lifecycle.start()
    lifecycle.start_item("ABCD2345")
    with pytest.raises(RuntimeError):
        lifecycle.skip_item("EFGH6789", "reason", ())


def test_completion_requires_no_active_item_and_is_terminal() -> None:
    lifecycle, _ = session()
    lifecycle.start()
    lifecycle.start_item("ABCD2345")
    with pytest.raises(RuntimeError):
        lifecycle.complete_item(item_summary())
    lifecycle.fail_item("ABCD2345", problem())
    lifecycle.complete_item(item_summary())
    with pytest.raises(RuntimeError):
        lifecycle.fail_run(problem())
    with pytest.raises(RuntimeError):
        lifecycle.start_item("EFGH6789")


def test_clean_temp_completion_has_distinct_terminal() -> None:
    lifecycle, stream = session()
    lifecycle.start()
    lifecycle.complete_clean_temp(
        CleanTempSummary(
            deleted_count=0,
            skipped_active_count=0,
            skipped_uncertain_count=0,
            failed_count=0,
        ),
        CleanTempDetails(deleted=[], skipped_active=[], skipped_uncertain=[], errors=[]),
    )
    assert json.loads(stream.getvalue().splitlines()[-1])["result_kind"] == "clean_temp_summary"
