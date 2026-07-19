from datetime import datetime
from enum import StrEnum
from pathlib import Path

from pydantic import field_validator, model_validator

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError, WarningProblem
from literature_pipeline.domain.models import SourceSnapshot, StrictModel, ZoteroKey


class ConvertRequest(StrictModel):
    item_key: ZoteroKey
    vault: Path
    attachment_key: ZoteroKey | None = None
    force: bool = False


class RefreshRequest(StrictModel):
    item_key: ZoteroKey
    vault: Path
    attachment_key: ZoteroKey | None = None


class TempWorkdirKind(StrEnum):
    MARKER_WORKDIR = "marker_workdir"
    DIAGNOSTIC_WORKDIR = "diagnostic_workdir"


class TransactionOperation(StrEnum):
    FULL_CONVERSION = "full_conversion"
    METADATA_REFRESH = "metadata_refresh"


class JournalState(StrEnum):
    STAGING_CREATED = "staging_created"
    STAGING_VALIDATED = "staging_validated"
    BACKUP_MOVE_PENDING = "backup_move_pending"
    BACKUP_MOVED = "backup_moved"
    PROMOTION_PENDING = "promotion_pending"
    PROMOTED = "promoted"
    BACKUP_CLEANUP_PENDING = "backup_cleanup_pending"
    COMPLETED = "completed"
    ROLLBACK_PENDING = "rollback_pending"
    ROLLBACK_COMPLETED = "rollback_completed"
    ROLLBACK_FAILED = "rollback_failed"


class RecoveryAction(StrEnum):
    NO_ACTION = "no_action"
    RESTART_CONVERSION = "restart_conversion"
    RESTORE_BACKUP = "restore_backup"
    VALIDATE_PROMOTED = "validate_promoted"
    VALIDATE_COMPLETED = "validate_completed"
    MANUAL_RECOVERY = "manual_recovery"


class LockProcessState(StrEnum):
    RUNNING = "running"
    STALE = "stale"
    UNCERTAIN = "uncertain"
    MISSING = "missing"


class StaleLockStatus(StrEnum):
    NO_LOCK = "no_lock"
    ACTIVE_LOCK = "active_lock"
    STALE_LOCK_CLEARED = "stale_lock_cleared"
    UNCERTAIN = "uncertain"


class StaleLockSuccessCode(StrEnum):
    STALE_WRITE_LOCK_CLEARED = "STALE_WRITE_LOCK_CLEARED"


class ValidationResult(StrictModel):
    valid: bool
    error: ErrorProblem | None = None
    warnings: tuple[WarningProblem, ...] = ()

    @model_validator(mode="after")
    def validate_state(self) -> "ValidationResult":
        if self.valid and self.error is not None:
            raise ValueError("valid result cannot contain error")
        if not self.valid and self.error is None:
            raise ValueError("invalid result requires error")
        return self

    def raise_for_error(self) -> None:
        if not self.valid:
            assert self.error is not None
            raise PipelineError(self.error)


class LockIdentity(StrictModel):
    vault: Path
    lock_path: Path
    run_id: str
    pid: int
    process_started_at: datetime
    file_identity: str | None = None

    @field_validator("process_started_at")
    @classmethod
    def require_aware_process_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("process_started_at must be timezone-aware")
        return value


class ReleaseResult(StrictModel):
    released: bool
    warning: WarningProblem | None = None
    error: ErrorProblem | None = None

    @model_validator(mode="after")
    def validate_state(self) -> "ReleaseResult":
        if self.released and self.error is not None:
            raise ValueError("released result cannot contain error")
        if not self.released and self.error is None:
            raise ValueError("unreleased result requires error")
        return self


class RecoveryInspection(StrictModel):
    item_dir: Path
    journal_state: JournalState | None
    requires_source_check: bool
    source_required_reason: str | None = None
    has_unique_backup: bool
    safe_action: RecoveryAction | None = None
    journal_run_id: str | None = None
    operation: TransactionOperation | None = None
    staging_dir: str | None = None
    backup_dir: str | None = None
    had_previous_generated: bool = False
    recovery_evidence: str | None = None
    generated_exists: bool = False
    generated_valid: bool = False
    staging_exists: bool = False
    backup_exists: bool = False
    filesystem_signature: str | None = None
    child_identities: tuple[tuple[str, tuple[int, ...]], ...] = ()


class RecoverySourceContext(StrictModel):
    accessible: bool
    source: SourceSnapshot | None = None

    @model_validator(mode="after")
    def validate_state(self) -> "RecoverySourceContext":
        if self.accessible and self.source is None:
            raise ValueError("accessible recovery source requires snapshot")
        if not self.accessible and self.source is not None:
            raise ValueError("inaccessible recovery source must not contain snapshot")
        return self


class RecoveryResult(StrictModel):
    action: RecoveryAction
    warnings: tuple[WarningProblem, ...] = ()


class PromotionResult(StrictModel):
    warnings: tuple[WarningProblem, ...] = ()


class TransactionHandle(StrictModel):
    run_id: str
    operation: TransactionOperation
    item_dir: Path
    staging_dir: Path
    had_previous_generated: bool


class NotesInitializationResult(StrictModel):
    created: bool
    warnings: tuple[WarningProblem, ...] = ()


class LockInspection(StrictModel):
    exists: bool
    valid_metadata: bool
    process_state: LockProcessState
    run_id: str | None = None
    pid: int | None = None


class StaleLockClearResult(StrictModel):
    status: StaleLockStatus
    code: ErrorCode | StaleLockSuccessCode | None = None

    @model_validator(mode="after")
    def validate_state(self) -> "StaleLockClearResult":
        expected: dict[
            StaleLockStatus, set[ErrorCode | StaleLockSuccessCode | None]
        ] = {
            StaleLockStatus.NO_LOCK: {None},
            StaleLockStatus.STALE_LOCK_CLEARED: {
                StaleLockSuccessCode.STALE_WRITE_LOCK_CLEARED
            },
            StaleLockStatus.ACTIVE_LOCK: {ErrorCode.WRITE_TASK_ALREADY_RUNNING},
            StaleLockStatus.UNCERTAIN: {
                ErrorCode.LOCK_METADATA_INVALID,
                ErrorCode.PROCESS_IDENTITY_UNAVAILABLE,
                ErrorCode.LOCK_CHANGED_DURING_CLEANUP,
                ErrorCode.LOCK_CLEAR_FAILED,
            },
        }
        if self.code not in expected[self.status]:
            raise ValueError("stale lock status and code differ")
        return self
