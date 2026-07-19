import json
from io import StringIO

import pytest

from literature_pipeline.domain.errors import WarningCode, WarningProblem
from literature_pipeline.protocol.events import CleanTempDetails, CleanTempSummary, ItemRunSummary
from literature_pipeline.protocol.output import ProtocolOutput


class FailFirstWriteStream(StringIO):
    def __init__(self) -> None:
        super().__init__()
        self._fail_next_write = True

    def write(self, value: str) -> int:
        if self._fail_next_write:
            self._fail_next_write = False
            raise OSError("simulated write failure")
        return super().write(value)


class RecordThenFailFlushStream(StringIO):
    def flush(self) -> None:
        raise OSError("simulated flush failure")


def test_writer_emits_monotonic_valid_jsonl() -> None:
    output = StringIO()
    writer = ProtocolOutput(output).create_jsonl_writer(run_id="run-1")
    writer.item_succeeded("ABCD2345", warnings=[])
    writer.item_skipped(
        "EFGH6789",
        reason="fingerprints_match",
        warnings=[
            WarningProblem(
                code=WarningCode.PDF_METADATA_MISMATCH,
                message="m",
                suggestion="s",
            )
        ],
    )

    rows = [json.loads(line) for line in output.getvalue().splitlines()]

    assert [row["sequence"] for row in rows] == [1, 2]
    assert rows[0]["warnings"] == []
    assert rows[1]["event"] == "item_skipped"
    assert rows[1]["warnings"][0]["code"] == "PDF_METADATA_MISMATCH"
    assert rows[1]["warnings"][0]["retryable"] is False


def test_summary_uses_five_mutually_exclusive_counts() -> None:
    output = StringIO()
    writer = ProtocolOutput(output).create_jsonl_writer(run_id="run-2")
    writer.item_run_completed(
        ItemRunSummary(
            total=5,
            succeeded=1,
            succeeded_with_warnings=1,
            skipped=1,
            skipped_with_warnings=1,
            failed=1,
        )
    )

    payload = json.loads(output.getvalue())

    assert payload["result_kind"] == "item_summary"
    assert "details" not in payload
    counts = {key: value for key, value in payload["summary"].items() if key != "total"}
    assert sum(counts.values()) == payload["summary"]["total"]


def test_clean_temp_uses_distinct_summary() -> None:
    output = StringIO()
    writer = ProtocolOutput(output).create_jsonl_writer(run_id="run-3")
    writer.clean_temp_run_completed(
        CleanTempSummary(
            deleted_count=2,
            skipped_active_count=1,
            skipped_uncertain_count=1,
            failed_count=0,
        ),
        details=CleanTempDetails(
            deleted=[],
            skipped_active=[],
            skipped_uncertain=[],
            errors=[],
        ),
    )

    payload = json.loads(output.getvalue())

    assert payload["result_kind"] == "clean_temp_summary"
    assert "total" not in payload["summary"]


def test_item_summary_rejects_counts_that_do_not_equal_total() -> None:
    with pytest.raises(ValueError):
        ItemRunSummary(
            total=2,
            succeeded=1,
            succeeded_with_warnings=0,
            skipped=0,
            skipped_with_warnings=0,
            failed=0,
        )


def test_validation_failure_does_not_consume_sequence() -> None:
    output = StringIO()
    writer = ProtocolOutput(output).create_jsonl_writer(run_id="run-validation")

    with pytest.raises(ValueError):
        writer.item_started("INVALID")  # type: ignore[arg-type]
    writer.run_started()

    row = json.loads(output.getvalue())
    assert row["sequence"] == 1


def test_write_failure_permanently_poisons_writer() -> None:
    output = FailFirstWriteStream()
    writer = ProtocolOutput(output).create_jsonl_writer(run_id="run-write-failure")

    with pytest.raises(OSError, match="simulated write failure"):
        writer.run_started()
    with pytest.raises(RuntimeError, match="unusable after stream I/O failure"):
        writer.run_started()


def test_flush_failure_after_recorded_line_poisons_writer_without_duplicate_sequence() -> None:
    output = RecordThenFailFlushStream()
    writer = ProtocolOutput(output).create_jsonl_writer(run_id="run-flush-failure")

    with pytest.raises(OSError, match="simulated flush failure"):
        writer.run_started()
    recorded = output.getvalue()
    assert json.loads(recorded)["sequence"] == 1

    with pytest.raises(RuntimeError, match="unusable after stream I/O failure"):
        writer.run_started()
    assert output.getvalue() == recorded
