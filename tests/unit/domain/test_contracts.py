from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from literature_pipeline.domain.contracts import (
    ConvertRequest,
    LockIdentity,
    RecoverySourceContext,
    ReleaseResult,
    StaleLockClearResult,
    StaleLockStatus,
    StaleLockSuccessCode,
    ValidationResult,
)
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.domain.models import SourceSnapshot
from literature_pipeline.domain.warnings import merge_warnings


def problem(code: ErrorCode = ErrorCode.INTERNAL_ERROR) -> ErrorProblem:
    return ErrorProblem(code=code, message="m", suggestion="s", retryable=False)


def test_requests_require_zotero_keys() -> None:
    request = ConvertRequest(item_key="ABCD2345", vault=Path("vault"), attachment_key="EFGH6789")
    assert request.item_key == "ABCD2345"
    with pytest.raises(ValidationError):
        ConvertRequest(item_key="O0000000", vault=Path("vault"))


@pytest.mark.parametrize(
    ("valid", "error"),
    [(True, problem()), (False, None)],
)
def test_validation_result_rejects_contradictory_states(
    valid: bool, error: ErrorProblem | None
) -> None:
    with pytest.raises(ValidationError):
        ValidationResult(valid=valid, error=error)


def test_validation_result_raises_pipeline_error() -> None:
    error = problem()
    with pytest.raises(PipelineError) as caught:
        ValidationResult(valid=False, error=error).raise_for_error()
    assert caught.value.problem is error


@pytest.mark.parametrize(
    ("released", "error"),
    [(True, problem()), (False, None)],
)
def test_release_result_rejects_contradictory_states(
    released: bool, error: ErrorProblem | None
) -> None:
    with pytest.raises(ValidationError):
        ReleaseResult(released=released, error=error)


def test_recovery_source_context_requires_exact_accessibility_mapping() -> None:
    snapshot = SourceSnapshot(size=1, mtime_ns=2, sha256="A" * 64)
    assert RecoverySourceContext(accessible=True, source=snapshot).source == snapshot
    for accessible, source in ((True, None), (False, snapshot)):
        with pytest.raises(ValidationError):
            RecoverySourceContext(accessible=accessible, source=source)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (StaleLockStatus.NO_LOCK, None),
        (StaleLockStatus.STALE_LOCK_CLEARED, StaleLockSuccessCode.STALE_WRITE_LOCK_CLEARED),
        (StaleLockStatus.ACTIVE_LOCK, ErrorCode.WRITE_TASK_ALREADY_RUNNING),
        (StaleLockStatus.UNCERTAIN, ErrorCode.LOCK_METADATA_INVALID),
        (StaleLockStatus.UNCERTAIN, ErrorCode.PROCESS_IDENTITY_UNAVAILABLE),
        (StaleLockStatus.UNCERTAIN, ErrorCode.LOCK_CHANGED_DURING_CLEANUP),
    ],
)
def test_stale_lock_clear_result_accepts_exact_mapping(
    status: StaleLockStatus, code: ErrorCode | StaleLockSuccessCode | None
) -> None:
    assert StaleLockClearResult(status=status, code=code).code == code


def test_stale_lock_clear_result_rejects_wrong_mapping() -> None:
    with pytest.raises(ValidationError):
        StaleLockClearResult(status=StaleLockStatus.ACTIVE_LOCK, code=None)


def test_source_snapshot_constraints_and_hash_normalization() -> None:
    snapshot = SourceSnapshot(size=0, mtime_ns=0, sha256="A" * 64)
    assert snapshot.sha256 == "a" * 64
    for values in (
        {"size": -1, "mtime_ns": 0, "sha256": "a" * 64},
        {"size": 0, "mtime_ns": -1, "sha256": "a" * 64},
        {"size": 0, "mtime_ns": 0, "sha256": "g" * 64},
    ):
        with pytest.raises(ValidationError):
            SourceSnapshot(**values)


def test_warning_merge_preserves_first_seen_and_ignores_retryable_for_identity() -> None:
    first = WarningProblem(code=WarningCode.LOG_WRITE_WARNING, message="m", suggestion="s")
    duplicate = first.model_copy(update={"retryable": True})
    second = WarningProblem(code=WarningCode.PDF_METADATA_MISMATCH, message="x", suggestion="y")
    assert merge_warnings([first, second], [duplicate]) == (first, second)


def test_lock_identity_requires_aware_process_timestamp() -> None:
    values = {
        "vault": Path("vault"),
        "lock_path": Path("vault/.lock"),
        "run_id": "run",
        "pid": 1,
    }
    aware = LockIdentity(**values, process_started_at=datetime.now(UTC))
    assert aware.process_started_at.utcoffset() is not None
    with pytest.raises(ValidationError):
        LockIdentity(**values, process_started_at=datetime(2026, 1, 1))
