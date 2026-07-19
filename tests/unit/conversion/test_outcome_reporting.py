from __future__ import annotations

import json
from datetime import UTC, datetime
from io import StringIO

from literature_pipeline.conversion.orchestrator import ItemOutcome
from literature_pipeline.conversion.outcome_reporting import OutcomeAccounting
from literature_pipeline.domain.contracts import ReleaseResult
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.protocol.session import RunContext, TaskProtocolSession
from literature_pipeline.protocol.writer import JsonlWriter


def _session() -> tuple[TaskProtocolSession, StringIO]:
    stream = StringIO()
    session = TaskProtocolSession(
        JsonlWriter(stream, "run-1"),
        RunContext(run_id="run-1", started_at=datetime.now(UTC)),
    )
    session.start()
    session.start_item("ABCD2345")
    return session, stream


def test_warning_outcome_is_terminal_before_release_and_counted_separately() -> None:
    session, stream = _session()
    accounting = OutcomeAccounting()
    warning = WarningProblem(
        code=WarningCode.PDF_METADATA_MISMATCH,
        message="warning",
        suggestion="review",
    )
    accounting.record(
        session,
        ItemOutcome(kind="succeeded", item_key="ABCD2345", warnings=(warning,)),
    )

    def release() -> ReleaseResult:
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        assert events[-1]["event"] == "item_succeeded"
        return ReleaseResult(released=True)

    assert accounting.complete_after_release(session, release) is True
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [event["event"] for event in events] == [
        "run_started",
        "item_started",
        "item_succeeded",
        "run_completed",
    ]
    assert events[-1]["summary"] == {
        "total": 1,
        "succeeded": 0,
        "succeeded_with_warnings": 1,
        "skipped": 0,
        "skipped_with_warnings": 0,
        "failed": 0,
    }


def test_release_failure_retains_item_terminal_and_never_completes_run() -> None:
    session, stream = _session()
    accounting = OutcomeAccounting()
    accounting.record(
        session,
        ItemOutcome(kind="skipped", item_key="ABCD2345", reason="fingerprints_match"),
    )
    problem = ErrorProblem(
        code=ErrorCode.LOCK_CLEAR_FAILED,
        message="release failed",
        suggestion="inspect lock",
        retryable=False,
    )

    assert accounting.complete_after_release(
        session, lambda: ReleaseResult(released=False, error=problem)
    ) is False
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [event["event"] for event in events] == [
        "run_started",
        "item_started",
        "item_skipped",
        "run_failed",
    ]


def test_release_exception_is_converted_to_run_failed_after_item_terminal() -> None:
    session, stream = _session()
    accounting = OutcomeAccounting()
    accounting.record(
        session, ItemOutcome(kind="succeeded", item_key="ABCD2345")
    )
    problem = ErrorProblem(
        code=ErrorCode.LOCK_OWNERSHIP_MISMATCH,
        message="ownership changed",
        suggestion="inspect lock",
        retryable=False,
    )

    def release() -> ReleaseResult:
        from literature_pipeline.domain.errors import PipelineError

        raise PipelineError(problem)

    assert accounting.complete_after_release(session, release) is False
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [event["event"] for event in events] == [
        "run_started",
        "item_started",
        "item_succeeded",
        "run_failed",
    ]


def test_failed_item_is_terminal_counted_and_next_item_can_continue() -> None:
    session, stream = _session()
    accounting = OutcomeAccounting()
    problem = ErrorProblem(
        code=ErrorCode.MARKER_CONVERSION_FAILED,
        message="conversion failed",
        suggestion="inspect source",
        retryable=False,
    )

    accounting.record_failed(session, "ABCD2345", problem)
    session.start_item("EFGH6789")
    accounting.record(session, ItemOutcome(kind="succeeded", item_key="EFGH6789"))
    warning = WarningProblem(
        code=WarningCode.PDF_METADATA_MISMATCH,
        message="warning",
        suggestion="review",
    )
    session.start_item("IJKL2345")
    accounting.record(
        session,
        ItemOutcome(kind="succeeded", item_key="IJKL2345", warnings=(warning,)),
    )
    session.start_item("MNPQ6789")
    accounting.record(
        session,
        ItemOutcome(kind="skipped", item_key="MNPQ6789", reason="fingerprints_match"),
    )
    session.start_item("QRST2345")
    accounting.record(
        session,
        ItemOutcome(
            kind="skipped",
            item_key="QRST2345",
            reason="fingerprints_match",
            warnings=(warning,),
        ),
    )

    assert accounting.complete_after_release(
        session, lambda: ReleaseResult(released=True)
    ) is True
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [event["event"] for event in events if event["event"] != "item_started"] == [
        "run_started",
        "item_failed",
        "item_succeeded",
        "item_succeeded",
        "item_skipped",
        "item_skipped",
        "run_completed",
    ]
    assert events[-1]["summary"] == {
        "total": 5,
        "succeeded": 1,
        "succeeded_with_warnings": 1,
        "skipped": 1,
        "skipped_with_warnings": 1,
        "failed": 1,
    }


def test_successful_release_warning_is_reported_before_run_completion() -> None:
    session, stream = _session()
    accounting = OutcomeAccounting()
    accounting.record(session, ItemOutcome(kind="succeeded", item_key="ABCD2345"))
    warning = WarningProblem(
        code=WarningCode.LOCK_ALREADY_MISSING,
        message="lock release needs review",
        suggestion="inspect the lock path",
    )
    reported: list[WarningProblem] = []

    assert accounting.complete_after_release(
        session,
        lambda: ReleaseResult(released=True, warning=warning),
        on_release_warning=reported.append,
    ) is True

    assert reported == [warning]
    assert json.loads(stream.getvalue().splitlines()[-1])["event"] == "run_completed"
