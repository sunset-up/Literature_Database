from __future__ import annotations

import json
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from literature_pipeline.cli import dependencies, task_commands
from literature_pipeline.cli.app import run_cli
from literature_pipeline.conversion.orchestrator import ItemOutcome
from literature_pipeline.domain.contracts import ReleaseResult
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.protocol.events import CleanTempDetails, CleanTempSummary
from literature_pipeline.protocol.output import ProtocolOutput
from literature_pipeline.protocol.session import RunContext


def invoke(args: list[str]) -> tuple[int, list[dict[str, object]]]:
    stream = StringIO()
    code = run_cli(
        args,
        ProtocolOutput(stream),
        RunContext(run_id="test-run", started_at=datetime.now(UTC)),
    )
    return code, [json.loads(line) for line in stream.getvalue().splitlines()]


class FakeLock:
    def __init__(self, order: list[str], *, release: ReleaseResult | None = None) -> None:
        self.order = order
        self.release_result = release or ReleaseResult(released=True)
        self.acquire_count = 0

    def acquire(self, vault: Path, run_id: str, command: str) -> object:
        self.acquire_count += 1
        self.order.append("acquire")
        return SimpleNamespace(vault=vault, run_id=run_id)

    def release(self, lock: object) -> ReleaseResult:
        self.order.append("release")
        return self.release_result


class FakeWorkdir:
    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.root = Path("work")

    def item_marker_dir(self, item_key: str) -> Path:
        self.order.append(f"work:{item_key}")
        return Path("work") / item_key / "marker"

    def cleanup(self) -> bool:
        self.order.append("cleanup")
        return True


class FakeContainer:
    def __init__(self, outcomes: dict[str, ItemOutcome | PipelineError], order: list[str]) -> None:
        self.outcomes = outcomes
        self.order = order

    def convert_one(
        self, item_key: str, lock: object, workdir: Path, **kwargs: object
    ) -> ItemOutcome:
        self.order.append(f"convert:{item_key}")
        outcome = self.outcomes[item_key]
        if isinstance(outcome, PipelineError):
            raise outcome
        return outcome

    def refresh_metadata(self, item_key: str, lock: object, **kwargs: object) -> ItemOutcome:
        self.order.append(f"refresh:{item_key}")
        outcome = self.outcomes[item_key]
        if isinstance(outcome, PipelineError):
            raise outcome
        return outcome

    def close(self) -> None:
        self.order.append("close")


def success(key: str, *, warned: bool = False, skipped: bool = False) -> ItemOutcome:
    warnings = (
        WarningProblem(
            code=WarningCode.LOG_WRITE_WARNING,
            message="warning",
            suggestion="inspect log",
        ),
    ) if warned else ()
    return ItemOutcome(
        kind="skipped" if skipped else "succeeded",
        item_key=key,
        reason="fingerprints_match" if skipped else None,
        warnings=warnings,
    )


def failure(message: str = "failed") -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.MARKER_CONVERSION_FAILED,
            message=message,
            suggestion="retry",
            retryable=True,
        )
    )


def install(monkeypatch, tmp_path: Path, outcomes: dict[str, ItemOutcome | PipelineError]):
    order: list[str] = []
    lock = FakeLock(order)
    workdir = FakeWorkdir(order)
    container = FakeContainer(outcomes, order)
    monkeypatch.setattr(dependencies, "build_lock", lambda: lock)
    monkeypatch.setattr(dependencies, "build_container", lambda: container)
    monkeypatch.setattr(dependencies, "create_marker_workdir", lambda *args, **kwargs: workdir)
    return order, lock


def test_convert_uses_one_session_lock_and_workdir(monkeypatch, tmp_path) -> None:
    order, lock = install(monkeypatch, tmp_path, {"ABCD2345": success("ABCD2345")})
    code, rows = invoke(["convert", "--item-key", "ABCD2345", "--vault", str(tmp_path)])
    assert code == 0
    assert [row["event"] for row in rows] == [
        "run_started", "item_started", "item_succeeded", "run_completed"
    ]
    assert [row["sequence"] for row in rows] == [1, 2, 3, 4]
    assert lock.acquire_count == 1
    assert order.index("cleanup") < order.index("release")


def test_batch_continues_and_counts_all_five_categories(monkeypatch, tmp_path) -> None:
    keys = ["ABCD2345", "BCDE3456", "CDEF4567", "DEFG5678", "EFGH6789"]
    outcomes = {
        keys[0]: success(keys[0]),
        keys[1]: success(keys[1], warned=True),
        keys[2]: success(keys[2], skipped=True),
        keys[3]: success(keys[3], skipped=True, warned=True),
        keys[4]: failure(),
    }
    order, lock = install(monkeypatch, tmp_path, outcomes)
    request = tmp_path / "batch.json"
    request.write_text(json.dumps({"schema_version": 1, "items": [{"item_key": k} for k in keys]}))

    code, rows = invoke(["convert-batch", "--request-file", str(request), "--vault", str(tmp_path)])

    assert code == 0
    assert [row["event"] for row in rows].count("item_failed") == 1
    assert rows[-1]["summary"] == {
        "total": 5,
        "succeeded": 1,
        "succeeded_with_warnings": 1,
        "skipped": 1,
        "skipped_with_warnings": 1,
        "failed": 1,
    }
    assert [value for value in order if value.startswith("convert:")] == [
        f"convert:{k}" for k in keys
    ]
    assert lock.acquire_count == 1


@pytest.mark.parametrize("payload", ["{", '{"schema_version":2,"items":[]}'])
def test_invalid_batch_request_is_task_protocol_error(monkeypatch, tmp_path, payload: str) -> None:
    request = tmp_path / "batch.json"
    request.write_text(payload)
    code, rows = invoke(["convert-batch", "--request-file", str(request), "--vault", str(tmp_path)])
    assert code == 2
    assert [row["event"] for row in rows] == ["run_started", "run_failed"]
    assert rows[-1]["error"]["code"] == "INVALID_REQUEST"


def test_release_failure_emits_only_run_failed_terminal(monkeypatch, tmp_path) -> None:
    _order, lock = install(monkeypatch, tmp_path, {"ABCD2345": success("ABCD2345")})
    lock.release_result = ReleaseResult(
        released=False,
        error=ErrorProblem(
            code=ErrorCode.LOCK_OWNERSHIP_MISMATCH,
            message="release failed",
            suggestion="inspect",
            retryable=False,
        ),
    )
    code, rows = invoke(["convert", "--item-key", "ABCD2345", "--vault", str(tmp_path)])
    assert code == 2
    assert rows[-1]["event"] == "run_failed"
    assert sum(row["event"] in {"run_completed", "run_failed"} for row in rows) == 1


def test_clean_temp_release_warning_is_logged_before_completion(
    monkeypatch, tmp_path
) -> None:
    order: list[str] = []
    warning = WarningProblem(
        code=WarningCode.LOCK_ALREADY_MISSING,
        message="release evidence",
        suggestion="inspect",
    )
    lock = FakeLock(order, release=ReleaseResult(released=True, warning=warning))
    monkeypatch.setattr(dependencies, "build_lock", lambda: lock)
    monkeypatch.setattr(
        dependencies,
        "clean_temp",
        lambda vault, identity: (
            CleanTempSummary(
                deleted_count=0,
                skipped_active_count=0,
                skipped_uncertain_count=0,
                failed_count=0,
            ),
            CleanTempDetails(
                deleted=[], skipped_active=[], skipped_uncertain=[], errors=[]
            ),
        ),
    )
    evidence: list[WarningProblem] = []
    monkeypatch.setattr(task_commands, "_record_release_warning", evidence.append)

    code, rows = invoke(["clean-temp", "--vault", str(tmp_path)])

    assert code == 0
    assert evidence == [warning]
    assert rows[-1]["event"] == "run_completed"


@pytest.mark.parametrize("command", ["init-notes", "verify", "clean-temp"])
def test_other_task_release_failures_exit_two(monkeypatch, tmp_path, command: str) -> None:
    order: list[str] = []
    lock = FakeLock(
        order,
        release=ReleaseResult(
            released=False,
            error=ErrorProblem(
                code=ErrorCode.LOCK_OWNERSHIP_MISMATCH,
                message="release failed",
                suggestion="inspect",
                retryable=False,
            ),
        ),
    )
    monkeypatch.setattr(dependencies, "build_lock", lambda: lock)
    if command == "init-notes":
        monkeypatch.setattr(
            dependencies,
            "initialize_notes",
            lambda vault, item_key, identity: success(item_key),
        )
        args = [command, "--item-key", "ABCD2345", "--vault", str(tmp_path)]
    elif command == "verify":
        monkeypatch.setattr(
            dependencies,
            "verify_item",
            lambda vault, item_key, repair, lock: success(item_key),
        )
        args = [
            command,
            "--item-key",
            "ABCD2345",
            "--vault",
            str(tmp_path),
            "--repair",
        ]
    else:
        monkeypatch.setattr(
            dependencies,
            "clean_temp",
            lambda vault, identity: (
                CleanTempSummary(
                    deleted_count=0,
                    skipped_active_count=0,
                    skipped_uncertain_count=0,
                    failed_count=0,
                ),
                CleanTempDetails(
                    deleted=[], skipped_active=[], skipped_uncertain=[], errors=[]
                ),
            ),
        )
        args = [command, "--vault", str(tmp_path)]

    code, rows = invoke(args)

    assert code == 2
    assert rows[-1]["event"] == "run_failed"
    assert sum(row["event"] in {"run_completed", "run_failed"} for row in rows) == 1


@pytest.mark.parametrize("command", ["convert-batch", "refresh-metadata"])
def test_batch_task_release_failures_exit_two(monkeypatch, tmp_path, command: str) -> None:
    order, lock = install(
        monkeypatch, tmp_path, {"ABCD2345": success("ABCD2345")}
    )
    lock.release_result = ReleaseResult(
        released=False,
        error=ErrorProblem(
            code=ErrorCode.LOCK_OWNERSHIP_MISMATCH,
            message="release failed",
            suggestion="inspect",
            retryable=False,
        ),
    )
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps({"schema_version": 1, "items": [{"item_key": "ABCD2345"}]})
    )

    code, rows = invoke(
        [command, "--request-file", str(request), "--vault", str(tmp_path)]
    )

    assert code == 2
    assert order[-1] == "release"
    assert rows[-1]["event"] == "run_failed"
    assert sum(row["event"] in {"run_completed", "run_failed"} for row in rows) == 1


def test_container_failure_after_acquire_still_releases(monkeypatch, tmp_path) -> None:
    order: list[str] = []
    lock = FakeLock(order)
    monkeypatch.setattr(dependencies, "build_lock", lambda: lock)
    monkeypatch.setattr(
        dependencies,
        "build_container",
        lambda: (_ for _ in ()).throw(RuntimeError("container probe")),
    )

    code, rows = invoke(
        ["convert", "--item-key", "ABCD2345", "--vault", str(tmp_path)]
    )

    assert code == 1
    assert order == ["acquire", "release"]
    assert rows[-1]["event"] == "run_failed"
    assert rows[-1]["error"]["code"] == "INTERNAL_ERROR"


def test_cleanup_exception_is_best_effort_and_release_still_completes(
    monkeypatch, tmp_path
) -> None:
    order, _lock = install(monkeypatch, tmp_path, {"ABCD2345": success("ABCD2345")})

    def explode() -> bool:
        order.append("cleanup")
        raise OSError("cleanup probe")

    monkeypatch.setattr(
        dependencies,
        "create_marker_workdir",
        lambda *args, **kwargs: SimpleNamespace(
            item_marker_dir=lambda key: Path("work") / key / "marker",
            cleanup=explode,
        ),
    )

    code, rows = invoke(
        ["convert", "--item-key", "ABCD2345", "--vault", str(tmp_path)]
    )

    assert code == 0
    assert order[-2:] == ["cleanup", "release"]
    assert [row["event"] for row in rows][-2:] == ["item_succeeded", "run_completed"]


def test_refresh_metadata_uses_one_lock_and_no_marker_workdir(monkeypatch, tmp_path) -> None:
    order, lock = install(monkeypatch, tmp_path, {"ABCD2345": success("ABCD2345")})
    monkeypatch.setattr(
        dependencies,
        "create_marker_workdir",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("marker workdir")),
    )
    request = tmp_path / "refresh.json"
    request.write_text(
        json.dumps({"schema_version": 1, "items": [{"item_key": "ABCD2345"}]})
    )

    code, rows = invoke(
        ["refresh-metadata", "--request-file", str(request), "--vault", str(tmp_path)]
    )

    assert code == 0
    assert lock.acquire_count == 1
    assert "refresh:ABCD2345" in order
    assert rows[-1]["event"] == "run_completed"


def test_init_notes_uses_one_lock(monkeypatch, tmp_path) -> None:
    order: list[str] = []
    lock = FakeLock(order)
    monkeypatch.setattr(dependencies, "build_lock", lambda: lock)
    monkeypatch.setattr(
        dependencies,
        "initialize_notes",
        lambda vault, item_key, identity: success(item_key),
    )

    code, rows = invoke(
        ["init-notes", "--item-key", "ABCD2345", "--vault", str(tmp_path)]
    )

    assert code == 0
    assert lock.acquire_count == 1
    assert order == ["acquire", "release"]
    assert rows[-1]["summary"]["succeeded"] == 1


def test_verify_repair_uses_one_lock(monkeypatch, tmp_path) -> None:
    order: list[str] = []
    lock = FakeLock(order)
    monkeypatch.setattr(dependencies, "build_lock", lambda: lock)
    monkeypatch.setattr(
        dependencies,
        "verify_item",
        lambda vault, item_key, repair, lock: success(item_key),
    )

    code, rows = invoke(
        [
            "verify",
            "--item-key",
            "ABCD2345",
            "--vault",
            str(tmp_path),
            "--repair",
        ]
    )

    assert code == 0
    assert lock.acquire_count == 1
    assert order == ["acquire", "release"]
    assert rows[-1]["event"] == "run_completed"


def test_clean_temp_uses_one_lock_and_clean_summary(monkeypatch, tmp_path) -> None:
    order: list[str] = []
    lock = FakeLock(order)
    monkeypatch.setattr(dependencies, "build_lock", lambda: lock)
    monkeypatch.setattr(
        dependencies,
        "clean_temp",
        lambda vault, identity: (
            CleanTempSummary(
                deleted_count=1,
                skipped_active_count=0,
                skipped_uncertain_count=0,
                failed_count=0,
            ),
            CleanTempDetails(
                deleted=["old"], skipped_active=[], skipped_uncertain=[], errors=[]
            ),
        ),
    )

    code, rows = invoke(["clean-temp", "--vault", str(tmp_path)])

    assert code == 0
    assert lock.acquire_count == 1
    assert order == ["acquire", "release"]
    assert rows[-1]["result_kind"] == "clean_temp_summary"
