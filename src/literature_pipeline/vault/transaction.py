from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from pydantic import Field, field_serializer, field_validator

from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.contracts import (
    JournalState,
    LockIdentity,
    PromotionResult,
    RecoveryAction,
    RecoveryInspection,
    RecoveryResult,
    RecoverySourceContext,
    TransactionHandle,
    TransactionOperation,
)
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.paths import item_directory, validate_output_root

_PathIdentity = tuple[int, int, int, int]
_UNSUPPORTED_DIRECTORY_FSYNC = {
    errno.EINVAL,
    errno.ENOSYS,
    getattr(errno, "ENOTSUP", errno.EINVAL),
    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
}


def _error(code: ErrorCode, message: str, suggestion: str, *, retryable: bool) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=code,
            message=message,
            suggestion=suggestion,
            retryable=retryable,
        )
    )


class Journal(StrictModel):
    schema_version: Literal[2] = 2
    run_id: str
    operation: TransactionOperation
    state: JournalState
    staging_dir: str | None = None
    backup_dir: str | None = None
    had_previous_generated: bool
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    recovery_evidence: str | None = None

    @field_validator("started_at", "updated_at")
    @classmethod
    def normalize_journal_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("journal timestamp must be timezone-aware")
        return value.astimezone(UTC)

    @field_serializer("started_at", "updated_at")
    def serialize_journal_timestamp(self, value: datetime) -> str:
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")

    def transition(self, state: JournalState) -> Journal:
        return self.model_copy(update={"state": state, "updated_at": datetime.now(UTC)})


class _LockMetadata(StrictModel):
    schema_version: Literal[1]
    vault: str
    run_id: str
    pid: int
    process_started_at: datetime
    lock_created_at: datetime | None = None
    command: str | None = None

    @field_validator("process_started_at")
    @classmethod
    def require_aware_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("lock timestamp must be timezone-aware")
        return value.astimezone(UTC)

    @field_serializer("process_started_at")
    def serialize_timestamp(self, value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class TransactionManager:
    def __init__(self, validate_generated: Callable[[Path], bool] | None = None) -> None:
        self._generated_validator = validate_generated or self._validate_generated_output
        self._recovery_expected: dict[str, tuple[int, ...]] = {}

    def begin(
        self,
        vault: Path,
        item_key: str,
        run_id: str,
        operation: TransactionOperation,
        lock: LockIdentity,
    ) -> TransactionHandle:
        self._recovery_expected = {}
        self._verify_lock(lock)
        root = validate_output_root(vault)
        if root != lock.vault.absolute().resolve(strict=True):
            raise self._ownership_error("Write lock belongs to a different Vault.")
        self._validate_run_id(run_id)
        if run_id != lock.run_id:
            raise self._ownership_error("Write lock belongs to a different run.")

        item_dir = item_directory(root, item_key)
        items_dir = item_dir.parent
        with ParentDirectoryHandle.open(root) as vault_handle:  # noqa: SIM117
            with self._mkdir_output(items_dir, vault_handle) as items_handle:
                self._verify_parent_handle(items_handle, items_dir, ErrorCode.PATH_OUTSIDE_VAULT)
                items_identity = self._checked_identity(items_dir, ErrorCode.PATH_OUTSIDE_VAULT)
                item_dir = item_directory(root, item_key)
                with self._mkdir_output(item_dir, items_handle) as item_handle:
                    self._verify_parent_handle(item_handle, item_dir, ErrorCode.PATH_OUTSIDE_VAULT)
                    item_identity = self._checked_identity(item_dir, ErrorCode.PATH_OUTSIDE_VAULT)
                    self._require_identity(items_dir, items_identity, ErrorCode.PATH_OUTSIDE_VAULT)
                    try:
                        self._fsync_directory(items_dir)
                    except OSError as exc:
                        raise _error(
                            ErrorCode.OUTPUT_ROOT_NOT_WRITABLE,
                            "Vault item root could not be persisted.",
                            "Check Vault storage health and permissions, then retry.",
                            retryable=True,
                        ) from exc
                    journal_path = item_dir / ".transaction.json"
                    try:
                        item_handle.read_bytes(journal_path.name)
                    except FileNotFoundError:
                        pass
                    else:
                        raise _error(
                            ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                            "An active transaction journal already exists for this item.",
                            "Recover or complete the prior transaction before retrying.",
                            retryable=False,
                        )
                    staging_name = f".staging-{run_id}"
                    staging_dir = item_dir / staging_name
                    had_previous_generated = (item_dir / "generated").is_dir()
                    backup_name = f".backup-{run_id}" if had_previous_generated else None
                    evidence_names = tuple(
                        name
                        for name in item_handle.list_names()
                        if name.startswith(".transaction.recovery-")
                        or name.startswith(".transaction.completed-invalid-")
                    )
                    if len(evidence_names) > 1:
                        raise self._state_error("Multiple recovery evidence journals exist.")
                    journal = Journal(
                        run_id=run_id,
                        operation=operation,
                        state=JournalState.STAGING_CREATED,
                        staging_dir=staging_name,
                        backup_dir=backup_name,
                        had_previous_generated=had_previous_generated,
                        recovery_evidence=evidence_names[0] if evidence_names else None,
                    )
                    journal_identity = self._write_journal(
                        journal_path,
                        journal,
                        parent_handle=item_handle,
                        replace=False,
                        path_change_code=ErrorCode.PATH_OUTSIDE_VAULT,
                    )
                    self._require_identity(item_dir, item_identity, ErrorCode.PATH_OUTSIDE_VAULT)
                    self._require_identity(
                        journal_path,
                        journal_identity,
                        ErrorCode.PATH_OUTSIDE_VAULT,
                        directory=False,
                    )
                    try:
                        with self._mkdir_staging(staging_dir, item_handle):
                            pass
                        self._require_identity(
                            item_dir, item_identity, ErrorCode.PATH_OUTSIDE_VAULT
                        )
                        self._fsync_directory(item_dir)
                    except PipelineError:
                        raise
                    except OSError as exc:
                        raise _error(
                            ErrorCode.OUTPUT_ROOT_NOT_WRITABLE,
                            "Transaction staging directory could not be created.",
                            "Check Vault permissions and recover the registered transaction.",
                            retryable=True,
                        ) from exc
        return TransactionHandle(
            run_id=run_id,
            operation=operation,
            item_dir=item_dir,
            staging_dir=staging_dir,
            had_previous_generated=had_previous_generated,
        )

    def mark_staging_validated(
        self,
        handle: TransactionHandle,
        lock: LockIdentity,
    ) -> None:
        self._recovery_expected = {}
        self._verify_lock(lock)
        if handle.run_id != lock.run_id:
            raise self._ownership_error("Transaction handle belongs to a different run.")
        self._validate_handle_shape(handle, lock)
        journal_path = handle.item_dir / ".transaction.json"
        item_identity = self._checked_identity(handle.item_dir)
        staging_identity = self._checked_identity(handle.staging_dir)
        journal_identity = self._checked_identity(journal_path, directory=False)
        with ParentDirectoryHandle.open(lock.vault) as vault_handle:  # noqa: SIM117
            with vault_handle.open_child("_items") as items_handle:
                with items_handle.open_child(handle.item_dir.name) as item_handle:
                    self._verify_parent_handle(
                        item_handle,
                        handle.item_dir,
                        ErrorCode.TRANSACTION_STATE_MISMATCH,
                    )
                    journal = self._read_journal(journal_path, item_handle)
                    self._require_current_handle_identities(
                        handle,
                        journal_path,
                        item_identity,
                        staging_identity,
                        journal_identity,
                    )
                    expected_staging = handle.staging_dir.name
                    if (
                        journal.run_id != handle.run_id
                        or journal.operation is not handle.operation
                        or journal.state is not JournalState.STAGING_CREATED
                        or journal.staging_dir != expected_staging
                        or journal.had_previous_generated != handle.had_previous_generated
                    ):
                        raise self._state_error(
                            "Transaction handle does not match the current journal."
                        )
                    self._require_current_handle_identities(
                        handle,
                        journal_path,
                        item_identity,
                        staging_identity,
                        journal_identity,
                    )
                    updated_journal_identity = self._write_journal(
                        journal_path,
                        journal.transition(JournalState.STAGING_VALIDATED),
                        parent_handle=item_handle,
                        replace=True,
                        path_change_code=ErrorCode.TRANSACTION_STATE_MISMATCH,
                    )
        self._require_current_handle_identities(
            handle,
            journal_path,
            item_identity,
            staging_identity,
            updated_journal_identity,
        )

    def promote(self, handle: TransactionHandle, lock: LockIdentity) -> PromotionResult:
        self._recovery_expected = {}
        self._verify_lock(lock)
        if handle.run_id != lock.run_id:
            raise self._ownership_error("Transaction handle belongs to a different run.")
        self._validate_handle_shape(handle, lock)
        journal_path = handle.item_dir / ".transaction.json"
        with ParentDirectoryHandle.open(lock.vault) as vault_handle:  # noqa: SIM117
            with vault_handle.open_child("_items") as items_handle:
                with items_handle.open_child(handle.item_dir.name) as item_handle:
                    self._verify_parent_handle(
                        item_handle, handle.item_dir, ErrorCode.TRANSACTION_STATE_MISMATCH
                    )
                    journal = self._read_journal(journal_path, item_handle)
                    self._require_journal_handle(journal, handle, JournalState.STAGING_VALIDATED)
                    backup_name = journal.backup_dir
                    try:
                        if journal.had_previous_generated:
                            if backup_name != f".backup-{handle.run_id}":
                                raise self._state_error("Transaction backup name is invalid.")
                            journal = self._write_state(
                                journal_path,
                                journal,
                                JournalState.BACKUP_MOVE_PENDING,
                                item_handle,
                            )
                            self._mutate_rename(
                                item_handle, handle.item_dir, "generated", backup_name
                            )
                            journal = self._write_state(
                                journal_path, journal, JournalState.BACKUP_MOVED, item_handle
                            )
                        journal = self._write_state(
                            journal_path, journal, JournalState.PROMOTION_PENDING, item_handle
                        )
                        self._mutate_rename(
                            item_handle, handle.item_dir, handle.staging_dir.name, "generated"
                        )
                        journal = self._write_state(
                            journal_path, journal, JournalState.PROMOTED, item_handle
                        )
                        if not self._generated_validator(handle.item_dir / "generated"):
                            raise ValueError("promoted generated output failed validation")
                        if backup_name is not None:
                            journal = self._write_state(
                                journal_path,
                                journal,
                                JournalState.BACKUP_CLEANUP_PENDING,
                                item_handle,
                            )
                            try:
                                self._mutate_remove_tree(
                                    item_handle, handle.item_dir, backup_name
                                )
                            except (OSError, RuntimeError, PipelineError) as cleanup:
                                raise _error(
                                    ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                                    "Promoted output is valid but backup cleanup is incomplete.",
                                    "Retry recovery to finish backup cleanup; do not restore it.",
                                    retryable=True,
                                ) from cleanup
                        journal = self._write_state(
                            journal_path, journal, JournalState.COMPLETED, item_handle
                        )
                        self._complete_transaction(item_handle, handle.item_dir, journal)
                    except PipelineError:
                        raise
                    except (OSError, RuntimeError, ValueError) as exc:
                        if backup_name is not None and self._child_exists(
                            item_handle, backup_name
                        ):
                            try:
                                journal = self._write_state(
                                    journal_path,
                                    journal,
                                    JournalState.ROLLBACK_PENDING,
                                    item_handle,
                                )
                                if self._child_exists(item_handle, "generated"):
                                    self._mutate_remove_tree(
                                        item_handle, handle.item_dir, "generated"
                                    )
                                self._mutate_rename(
                                    item_handle, handle.item_dir, backup_name, "generated"
                                )
                                if not self._generated_validator(handle.item_dir / "generated"):
                                    raise ValueError("restored backup failed validation")
                                self._write_state(
                                    journal_path,
                                    journal,
                                    JournalState.ROLLBACK_COMPLETED,
                                    item_handle,
                                )
                            except (OSError, RuntimeError, ValueError, PipelineError) as rollback:
                                with suppress(PipelineError):
                                    self._write_state(
                                        journal_path,
                                        journal,
                                        JournalState.ROLLBACK_FAILED,
                                        item_handle,
                                    )
                                raise _error(
                                    ErrorCode.TRANSACTION_ROLLBACK_FAILED,
                                    "Generated output promotion and rollback both failed.",
                                    "Retain the transaction evidence for manual recovery.",
                                    retryable=False,
                                ) from rollback
                        raise _error(
                            ErrorCode.TRANSACTION_PROMOTION_FAILED,
                            "Generated output promotion failed.",
                            "Recover the recorded transaction before retrying.",
                            retryable=True,
                        ) from exc
        return PromotionResult()

    def inspect_recovery(
        self, item_dir: Path, lock: LockIdentity
    ) -> RecoveryInspection:
        return self._inspect_recovery(item_dir, lock, verify_lock=True)

    def inspect_recovery_readonly(
        self, item_dir: Path, vault: Path
    ) -> RecoveryInspection:
        try:
            lexical = vault.absolute()
            canonical = lexical.resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise self._state_error("Read-only recovery Vault is unavailable.") from exc
        if canonical != lexical:
            raise self._state_error("Read-only recovery Vault uses an unsafe alias.")
        diagnostic_identity = LockIdentity(
            vault=canonical,
            lock_path=canonical / ".diagnostic-readonly.lock",
            run_id="diagnostic-readonly",
            pid=0,
            process_started_at=datetime.now(UTC),
        )
        return self._inspect_recovery(
            item_dir, diagnostic_identity, verify_lock=False
        )

    def _inspect_recovery(
        self,
        item_dir: Path,
        lock: LockIdentity,
        *,
        verify_lock: bool,
    ) -> RecoveryInspection:
        if verify_lock:
            self._verify_lock(lock)
        expected_parent = lock.vault.resolve(strict=True) / "_items"
        if item_dir.absolute().parent != expected_parent:
            raise self._state_error("Recovery item does not belong to the locked Vault.")
        if not item_dir.exists():
            return RecoveryInspection(
                item_dir=item_dir,
                journal_state=None,
                requires_source_check=False,
                has_unique_backup=False,
                safe_action=RecoveryAction.NO_ACTION,
            )
        with ParentDirectoryHandle.open(lock.vault) as vault_handle:  # noqa: SIM117
            with vault_handle.open_child("_items") as items_handle:
                with items_handle.open_child(item_dir.name) as item_handle:
                    self._verify_parent_handle(
                        item_handle, item_dir, ErrorCode.TRANSACTION_STATE_MISMATCH
                    )
                    names = item_handle.list_names()
                    if ".transaction.json" not in names:
                        return RecoveryInspection(
                            item_dir=item_dir,
                            journal_state=None,
                            requires_source_check=False,
                            has_unique_backup=False,
                            safe_action=RecoveryAction.NO_ACTION,
                        )
                    journal_bytes = item_handle.read_bytes(".transaction.json")
                    try:
                        journal = Journal.model_validate_json(journal_bytes)
                    except ValueError as exc:
                        raise _error(
                            ErrorCode.TRANSACTION_JOURNAL_INVALID,
                            "Transaction journal is invalid.",
                            "Retain the item for manual recovery.",
                            retryable=False,
                        ) from exc
                    if not self._valid_evidence_name(journal.recovery_evidence):
                        raise _error(
                            ErrorCode.TRANSACTION_JOURNAL_INVALID,
                            "Transaction recovery evidence reference is invalid.",
                            "Retain the item for manual recovery.",
                            retryable=False,
                        )
                    if (
                        journal.recovery_evidence is not None
                        and journal.recovery_evidence not in names
                    ):
                        raise self._state_error("Referenced recovery evidence is missing.")
                    staging_names = tuple(n for n in names if n.startswith(".staging-"))
                    backup_names = tuple(n for n in names if n.startswith(".backup-"))
                    if len(staging_names) > 1 or len(backup_names) > 1:
                        raise self._state_error("Multiple transaction directories exist.")
                    if staging_names and staging_names[0] != journal.staging_dir:
                        raise self._state_error("Staging directory does not match journal run.")
                    if backup_names and backup_names[0] != journal.backup_dir:
                        raise self._state_error("Backup directory does not match journal run.")
                    if journal.staging_dir != f".staging-{journal.run_id}":
                        raise self._state_error("Journal staging directory does not match run.")
                    expected_backup = (
                        f".backup-{journal.run_id}" if journal.had_previous_generated else None
                    )
                    if journal.backup_dir != expected_backup:
                        raise self._state_error("Journal backup directory does not match run.")
                    generated_exists = "generated" in names
                    staging_exists = journal.staging_dir in names
                    backup_exists = journal.backup_dir in names if journal.backup_dir else False
                    generated_valid = generated_exists and self._generated_validator(
                        item_dir / "generated"
                    )
                    identity_names = tuple(
                        name
                        for name in names
                        if name == "generated"
                        or name == ".transaction.json"
                        or name.startswith(".staging-")
                        or name.startswith(".backup-")
                        or (
                            name.startswith(".transaction.")
                            and name.endswith(".json")
                        )
                    )
                    try:
                        child_identities = tuple(
                            (name, item_handle.child_identity(name))
                            for name in identity_names
                        )
                    except OSError as exc:
                        raise self._state_error(
                            "Transaction child identity changed during inspection."
                        ) from exc
                    requires_source = (
                        journal.state is JournalState.COMPLETED
                        and not generated_valid
                        and not backup_exists
                        and not staging_exists
                    )
                    safe_action = self._classify_recovery(
                        journal,
                        generated_exists,
                        generated_valid,
                        staging_exists,
                        backup_exists,
                    )
                    signature = hashlib.sha256(
                        journal_bytes
                        + b"\0"
                        + repr(child_identities).encode("utf-8")
                        + b"\0"
                        + str(generated_valid).encode("ascii")
                    ).hexdigest()
                    return RecoveryInspection(
                        item_dir=item_dir,
                        journal_state=journal.state,
                        requires_source_check=requires_source,
                        source_required_reason=(
                            ErrorCode.COMPLETED_OUTPUT_INVALID.value
                            if requires_source
                            else None
                        ),
                        has_unique_backup=backup_exists,
                        safe_action=safe_action,
                        journal_run_id=journal.run_id,
                        operation=journal.operation,
                        staging_dir=journal.staging_dir,
                        backup_dir=journal.backup_dir,
                        had_previous_generated=journal.had_previous_generated,
                        recovery_evidence=journal.recovery_evidence,
                        generated_exists=generated_exists,
                        generated_valid=generated_valid,
                        staging_exists=staging_exists,
                        backup_exists=backup_exists,
                        filesystem_signature=signature,
                        child_identities=child_identities,
                    )

    def apply_recovery(
        self,
        inspection: RecoveryInspection,
        source: RecoverySourceContext | None,
        lock: LockIdentity,
    ) -> RecoveryResult:
        self._verify_lock(lock)
        if inspection.journal_state is None:
            return RecoveryResult(action=RecoveryAction.NO_ACTION)
        current = self.inspect_recovery(inspection.item_dir, lock)
        if current != inspection:
            raise self._state_error("Transaction changed between inspection and recovery.")
        if inspection.requires_source_check and source is None:
            raise self._state_error("Recovery source context is required.")
        item_dir = inspection.item_dir
        with ParentDirectoryHandle.open(lock.vault) as vault_handle:  # noqa: SIM117
            with vault_handle.open_child("_items") as items_handle:
                with items_handle.open_child(item_dir.name) as item_handle:
                    self._recovery_expected = dict(inspection.child_identities)
                    self._verify_active_recovery_identities(item_handle)
                    journal = self._read_journal(item_dir / ".transaction.json", item_handle)
                    state = journal.state
                    if state is JournalState.ROLLBACK_FAILED:
                        return RecoveryResult(action=RecoveryAction.MANUAL_RECOVERY)
                    if state is JournalState.COMPLETED:
                        return self._recover_completed(
                            item_handle, item_dir, journal, inspection, source
                        )
                    if state in {JournalState.STAGING_CREATED, JournalState.STAGING_VALIDATED}:
                        if inspection.staging_exists:
                            self._mutate_remove_tree(
                                item_handle, item_dir, journal.staging_dir or ""
                            )
                        if state is JournalState.STAGING_CREATED:
                            self._archive_journal(item_handle, item_dir, journal, "recovery")
                        else:
                            self._mutate_remove_file(item_handle, item_dir, ".transaction.json")
                        return RecoveryResult(action=RecoveryAction.RESTART_CONVERSION)
                    if state in {
                        JournalState.BACKUP_MOVE_PENDING,
                        JournalState.BACKUP_MOVED,
                    }:
                        if inspection.generated_exists and not inspection.backup_exists:
                            if inspection.staging_exists:
                                self._mutate_remove_tree(
                                    item_handle, item_dir, journal.staging_dir or ""
                                )
                            self._mutate_remove_file(item_handle, item_dir, ".transaction.json")
                            return RecoveryResult(action=RecoveryAction.RESTART_CONVERSION)
                        if not inspection.generated_exists and inspection.backup_exists:
                            self._restore_backup(item_handle, item_dir, journal, inspection)
                            return RecoveryResult(action=RecoveryAction.RESTORE_BACKUP)
                        raise self._state_error("Backup move state is inconsistent.")
                    if state is JournalState.PROMOTION_PENDING:
                        if inspection.generated_exists and not inspection.staging_exists:
                            return self._recover_promoted(
                                item_handle, item_dir, journal, inspection
                            )
                        if inspection.generated_exists and inspection.staging_exists:
                            self._mutate_remove_tree(item_handle, item_dir, "generated")
                        if inspection.backup_exists:
                            self._restore_backup(item_handle, item_dir, journal, inspection)
                            return RecoveryResult(action=RecoveryAction.RESTORE_BACKUP)
                        if inspection.staging_exists:
                            self._mutate_remove_tree(
                                item_handle, item_dir, journal.staging_dir or ""
                            )
                        self._mutate_remove_file(item_handle, item_dir, ".transaction.json")
                        return RecoveryResult(action=RecoveryAction.RESTART_CONVERSION)
                    if state in {
                        JournalState.PROMOTED,
                        JournalState.BACKUP_CLEANUP_PENDING,
                    }:
                        return self._recover_promoted(item_handle, item_dir, journal, inspection)
                    if state is JournalState.ROLLBACK_PENDING:
                        if inspection.backup_exists:
                            self._restore_backup(item_handle, item_dir, journal, inspection)
                            return RecoveryResult(action=RecoveryAction.RESTORE_BACKUP)
                        if inspection.generated_valid:
                            journal = self._write_state(
                                item_dir / ".transaction.json",
                                journal,
                                JournalState.ROLLBACK_COMPLETED,
                                item_handle,
                            )
                            if inspection.staging_exists and journal.staging_dir:
                                self._mutate_remove_tree(
                                    item_handle, item_dir, journal.staging_dir
                                )
                            self._mutate_remove_file(
                                item_handle, item_dir, ".transaction.json"
                            )
                            return RecoveryResult(
                                action=RecoveryAction.RESTORE_BACKUP,
                                warnings=(
                                    WarningProblem(
                                        code=WarningCode.RECOVERED_PREVIOUS_OUTPUT,
                                        message="The applied rollback was completed.",
                                        suggestion="Retry the interrupted conversion.",
                                    ),
                                ),
                            )
                        else:
                            self._write_state(
                                item_dir / ".transaction.json",
                                journal,
                                JournalState.ROLLBACK_FAILED,
                                item_handle,
                            )
                            return RecoveryResult(action=RecoveryAction.MANUAL_RECOVERY)
                    if state is JournalState.ROLLBACK_COMPLETED:
                        if not inspection.generated_valid:
                            raise self._state_error("Restored generated output is invalid.")
                        if inspection.staging_exists:
                            self._mutate_remove_tree(
                                item_handle, item_dir, journal.staging_dir or ""
                            )
                        self._mutate_remove_file(item_handle, item_dir, ".transaction.json")
                        return RecoveryResult(
                            action=RecoveryAction.RESTART_CONVERSION,
                            warnings=(
                                WarningProblem(
                                    code=WarningCode.RECOVERED_PREVIOUS_OUTPUT,
                                    message="The previous generated output was restored.",
                                    suggestion="Retry the interrupted conversion.",
                                ),
                            ),
                        )
                    raise self._state_error("Transaction journal state is not recoverable.")


    @staticmethod
    def _classify_recovery(
        journal: Journal,
        generated: bool,
        generated_valid: bool,
        staging: bool,
        backup: bool,
    ) -> RecoveryAction:
        state = journal.state
        if state is JournalState.STAGING_CREATED:
            if backup or journal.had_previous_generated != generated:
                raise TransactionManager._state_error("Early transaction state is inconsistent.")
            return RecoveryAction.RESTART_CONVERSION
        if state is JournalState.STAGING_VALIDATED:
            if backup or not staging or journal.had_previous_generated != generated:
                raise TransactionManager._state_error("Validated staging state is inconsistent.")
            return RecoveryAction.RESTART_CONVERSION
        if state is JournalState.BACKUP_MOVE_PENDING:
            if (
                journal.had_previous_generated
                and staging
                and ((generated and not backup) or (backup and not generated))
            ):
                return (
                    RecoveryAction.RESTORE_BACKUP
                    if backup
                    else RecoveryAction.RESTART_CONVERSION
                )
            raise TransactionManager._state_error("Backup move pending state is inconsistent.")
        if state is JournalState.BACKUP_MOVED:
            if journal.had_previous_generated and staging and backup and not generated:
                return RecoveryAction.RESTORE_BACKUP
            raise TransactionManager._state_error("Backup moved state is inconsistent.")
        if state is JournalState.PROMOTION_PENDING:
            if journal.had_previous_generated:
                if not backup:
                    raise TransactionManager._state_error(
                        "Existing-output promotion has no matching backup."
                    )
                if generated and not staging:
                    return RecoveryAction.VALIDATE_PROMOTED
                if staging:
                    return RecoveryAction.RESTORE_BACKUP
                raise TransactionManager._state_error(
                    "Existing-output promotion pending state is inconsistent."
                )
            if backup:
                raise TransactionManager._state_error(
                    "First promotion has an unexpected backup."
                )
            if generated and not staging:
                return RecoveryAction.VALIDATE_PROMOTED
            if staging:
                return RecoveryAction.RESTART_CONVERSION
            raise TransactionManager._state_error("Promotion pending state is inconsistent.")
        if state is JournalState.PROMOTED:
            if generated and not staging and (
                journal.had_previous_generated or not backup
            ):
                return RecoveryAction.VALIDATE_PROMOTED
            raise TransactionManager._state_error("Promoted state has no generated output.")
        if state is JournalState.BACKUP_CLEANUP_PENDING:
            if journal.had_previous_generated and generated and not staging:
                return RecoveryAction.VALIDATE_PROMOTED
            raise TransactionManager._state_error(
                "Backup cleanup pending state is inconsistent."
            )
        if state is JournalState.ROLLBACK_PENDING:
            if not journal.had_previous_generated:
                raise TransactionManager._state_error(
                    "First conversion cannot enter rollback pending."
                )
            if backup or (generated and generated_valid):
                return RecoveryAction.RESTORE_BACKUP
            return RecoveryAction.MANUAL_RECOVERY
        if state is JournalState.ROLLBACK_COMPLETED:
            if generated and generated_valid and not staging and not backup:
                return RecoveryAction.RESTART_CONVERSION
            raise TransactionManager._state_error("Rollback completed output is invalid.")
        if state is JournalState.ROLLBACK_FAILED:
            return RecoveryAction.MANUAL_RECOVERY
        if state is JournalState.COMPLETED:
            if generated_valid:
                return RecoveryAction.VALIDATE_COMPLETED
            if backup:
                return RecoveryAction.MANUAL_RECOVERY
            if staging:
                raise TransactionManager._state_error(
                    "Invalid completed output retains a staging directory."
                )
            return RecoveryAction.RESTART_CONVERSION
        raise TransactionManager._state_error("Unknown transaction recovery state.")

    def _recover_completed(
        self,
        item_handle: ParentDirectoryHandle,
        item_dir: Path,
        journal: Journal,
        inspection: RecoveryInspection,
        source: RecoverySourceContext | None,
    ) -> RecoveryResult:
        if inspection.generated_valid:
            for name in (journal.staging_dir, journal.backup_dir):
                if name and self._child_exists(item_handle, name):
                    self._mutate_remove_tree(item_handle, item_dir, name)
            self._complete_transaction(item_handle, item_dir, journal)
            return RecoveryResult(action=RecoveryAction.VALIDATE_COMPLETED)
        if inspection.backup_exists:
            return RecoveryResult(action=RecoveryAction.MANUAL_RECOVERY)
        if source is None or not source.accessible:
            raise _error(
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                "Completed output is invalid and its source is unavailable.",
                "Restore source access or recover the item manually.",
                retryable=False,
            )
        self._archive_journal(item_handle, item_dir, journal, "completed-invalid")
        return RecoveryResult(action=RecoveryAction.RESTART_CONVERSION)

    def _recover_promoted(
        self,
        item_handle: ParentDirectoryHandle,
        item_dir: Path,
        journal: Journal,
        inspection: RecoveryInspection,
    ) -> RecoveryResult:
        journal_path = item_dir / ".transaction.json"
        if inspection.generated_valid:
            backup_dir = journal.backup_dir
            if inspection.backup_exists and backup_dir:
                journal = self._write_state(
                    journal_path, journal, JournalState.BACKUP_CLEANUP_PENDING, item_handle
                )
                self._mutate_remove_tree(item_handle, item_dir, backup_dir)
            journal = self._write_state(journal_path, journal, JournalState.COMPLETED, item_handle)
            self._complete_transaction(item_handle, item_dir, journal)
            return RecoveryResult(action=RecoveryAction.VALIDATE_PROMOTED)
        if inspection.backup_exists and journal.backup_dir:
            self._restore_backup(item_handle, item_dir, journal, inspection)
            return RecoveryResult(action=RecoveryAction.RESTORE_BACKUP)
        if journal.had_previous_generated:
            raise _error(
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                "Promoted output is invalid and the previous backup is unavailable.",
                "Recover the item manually.",
                retryable=False,
            )
        if inspection.generated_exists:
            self._mutate_remove_tree(item_handle, item_dir, "generated")
        self._mutate_remove_file(item_handle, item_dir, ".transaction.json")
        return RecoveryResult(action=RecoveryAction.RESTART_CONVERSION)

    def _restore_backup(
        self,
        item_handle: ParentDirectoryHandle,
        item_dir: Path,
        journal: Journal,
        inspection: RecoveryInspection,
    ) -> None:
        backup = journal.backup_dir
        if backup is None or not inspection.backup_exists:
            raise self._state_error("A unique matching backup is required.")
        journal_path = item_dir / ".transaction.json"
        journal = self._write_state(
            journal_path, journal, JournalState.ROLLBACK_PENDING, item_handle
        )
        if inspection.generated_exists and self._child_exists(item_handle, "generated"):
            self._mutate_remove_tree(item_handle, item_dir, "generated")
        self._mutate_rename(item_handle, item_dir, backup, "generated")
        if not self._generated_validator(item_dir / "generated"):
            self._write_state(journal_path, journal, JournalState.ROLLBACK_FAILED, item_handle)
            raise _error(
                ErrorCode.TRANSACTION_ROLLBACK_FAILED,
                "The previous generated output could not be validated after restore.",
                "Retain all transaction evidence for manual recovery.",
                retryable=False,
            )
        journal = self._write_state(
            journal_path, journal, JournalState.ROLLBACK_COMPLETED, item_handle
        )
        if inspection.staging_exists and journal.staging_dir:
            self._mutate_remove_tree(item_handle, item_dir, journal.staging_dir)
        self._mutate_remove_file(item_handle, item_dir, ".transaction.json")

    def _archive_journal(
        self,
        item_handle: ParentDirectoryHandle,
        item_dir: Path,
        journal: Journal,
        kind: str,
    ) -> str:
        evidence = f".transaction.{kind}-{journal.run_id}.json"
        if self._child_exists(item_handle, evidence):
            raise self._state_error("Recovery evidence already exists.")
        self._mutate_rename(item_handle, item_dir, ".transaction.json", evidence)
        return evidence

    def _complete_transaction(
        self,
        item_handle: ParentDirectoryHandle,
        item_dir: Path,
        journal: Journal,
    ) -> None:
        evidence = journal.recovery_evidence
        if not self._valid_evidence_name(evidence):
            raise self._state_error("Journal recovery evidence name is invalid.")
        self._mutate_remove_file(item_handle, item_dir, ".transaction.json")
        if evidence is not None and self._child_exists(item_handle, evidence):
            self._mutate_remove_file(item_handle, item_dir, evidence)

    @staticmethod
    def _valid_evidence_name(evidence: str | None) -> bool:
        if evidence is None:
            return True
        return (
            evidence == Path(evidence).name
            and not any(separator in evidence for separator in ("/", "\\"))
            and (
                evidence.startswith(".transaction.recovery-")
                or evidence.startswith(".transaction.completed-invalid-")
            )
            and evidence.endswith(".json")
        )

    def _write_state(
        self,
        path: Path,
        journal: Journal,
        state: JournalState,
        item_handle: ParentDirectoryHandle,
    ) -> Journal:
        self._verify_active_recovery_identities(item_handle)
        updated = journal.transition(state)
        self._write_journal(
            path,
            updated,
            parent_handle=item_handle,
            replace=True,
            path_change_code=ErrorCode.TRANSACTION_STATE_MISMATCH,
        )
        if self._recovery_expected:
            self._recovery_expected[path.name] = item_handle.child_identity(path.name)
        return updated

    @staticmethod
    def _require_journal_handle(
        journal: Journal, handle: TransactionHandle, expected_state: JournalState
    ) -> None:
        if (
            journal.run_id != handle.run_id
            or journal.operation is not handle.operation
            or journal.state is not expected_state
            or journal.staging_dir != handle.staging_dir.name
            or journal.had_previous_generated != handle.had_previous_generated
            or journal.backup_dir
            != (f".backup-{handle.run_id}" if handle.had_previous_generated else None)
        ):
            raise TransactionManager._state_error(
                "Transaction handle does not match current journal."
            )

    @staticmethod
    def _child_exists(item_handle: ParentDirectoryHandle, name: str) -> bool:
        return name in item_handle.list_names()

    def _mutate_rename(
        self,
        item_handle: ParentDirectoryHandle,
        item_dir: Path,
        source: str,
        destination: str,
    ) -> None:
        self._verify_active_recovery_identities(item_handle)
        item_handle.verify_path(item_dir)
        item_handle.rename_child(source, destination)
        item_handle.verify_path(item_dir)
        self._recovery_expected.pop(source, None)
        if self._recovery_expected:
            self._recovery_expected[destination] = item_handle.child_identity(destination)

    def _mutate_remove_tree(
        self, item_handle: ParentDirectoryHandle, item_dir: Path, name: str
    ) -> None:
        self._verify_active_recovery_identities(item_handle)
        item_handle.verify_path(item_dir)
        item_handle.remove_tree(name)
        item_handle.verify_path(item_dir)
        self._recovery_expected.pop(name, None)

    def _mutate_remove_file(
        self, item_handle: ParentDirectoryHandle, item_dir: Path, name: str
    ) -> None:
        self._verify_active_recovery_identities(item_handle)
        item_handle.verify_path(item_dir)
        item_handle.remove_file(name)
        item_handle.verify_path(item_dir)
        self._recovery_expected.pop(name, None)

    def _verify_active_recovery_identities(
        self, item_handle: ParentDirectoryHandle
    ) -> None:
        try:
            for name, expected in self._recovery_expected.items():
                if item_handle.child_identity(name) != expected:
                    raise OSError(errno.ESTALE, "transaction child identity changed")
        except OSError as exc:
            raise self._state_error(
                "Transaction child identity changed before recovery mutation."
            ) from exc

    @staticmethod
    def _validate_generated_output(generated_dir: Path) -> bool:
        try:
            from literature_pipeline.vault.generated_validator import GeneratedOutputValidator
            from literature_pipeline.vault.manifest import ManifestStore

            manifest = ManifestStore().load(generated_dir)
            return GeneratedOutputValidator().validate(generated_dir, manifest).valid
        except (OSError, RuntimeError, ValueError, PipelineError):
            return False

    def _verify_lock(self, lock: LockIdentity) -> None:
        if lock.file_identity is None:
            raise self._ownership_error("Write lock has no file identity.")
        try:
            with ParentDirectoryHandle.open(lock.lock_path.parent) as lock_parent:
                raw, native_identity = lock_parent.read_bytes_with_identity(
                    lock.lock_path.name
                )
            metadata = _LockMetadata.model_validate_json(raw)
            native_token = ":".join(str(part) for part in native_identity)
            legacy_identity = self._file_identity(lock.lock_path)
            lock_vault = lock.vault.absolute().resolve(strict=True)
            metadata_vault = Path(metadata.vault).absolute().resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise self._ownership_error(
                "Active write lock metadata is missing or invalid."
            ) from exc
        if (
            metadata_vault != lock_vault
            or metadata.run_id != lock.run_id
            or metadata.pid != lock.pid
            or metadata.process_started_at != lock.process_started_at.astimezone(UTC)
            or lock.file_identity not in {native_token, legacy_identity}
        ):
            raise self._ownership_error("Active write lock ownership does not match.")

    @staticmethod
    def _file_identity(path: Path) -> str:
        value = path.stat()
        return f"{value.st_dev}:{value.st_ino}:{value.st_size}:{value.st_mtime_ns}"

    @staticmethod
    def _validate_run_id(run_id: str) -> None:
        try:
            windows = PureWindowsPath(run_id)
            posix = PurePosixPath(run_id)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise _error(
                ErrorCode.INVALID_REQUEST,
                "Run identifier is invalid.",
                "Start a new conversion run.",
                retryable=False,
            ) from exc
        if (
            not run_id
            or run_id in {".", ".."}
            or "/" in run_id
            or "\\" in run_id
            or bool(windows.drive)
            or windows.is_absolute()
            or posix.is_absolute()
        ):
            raise _error(
                ErrorCode.INVALID_REQUEST,
                "Run identifier is not a safe leaf name.",
                "Start a new conversion run.",
                retryable=False,
            )

    @staticmethod
    def _mkdir_output(path: Path, parent_handle: ParentDirectoryHandle) -> ParentDirectoryHandle:
        try:
            return parent_handle.mkdir_child(path.name, exist_ok=True)
        except OSError as exc:
            raise _error(
                ErrorCode.OUTPUT_ROOT_NOT_WRITABLE,
                "Vault item output root could not be created.",
                "Check Vault permissions and retry.",
                retryable=True,
            ) from exc

    @staticmethod
    def _mkdir_staging(path: Path, parent_handle: ParentDirectoryHandle) -> ParentDirectoryHandle:
        return parent_handle.mkdir_child(path.name, exist_ok=False)

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        descriptor: int | None = None
        try:
            descriptor = os.open(path, flags)
            os.fsync(descriptor)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_DIRECTORY_FSYNC:
                raise
        finally:
            if descriptor is not None:
                with suppress(OSError):
                    os.close(descriptor)

    def _write_journal(
        self,
        path: Path,
        journal: Journal,
        *,
        parent_handle: ParentDirectoryHandle | None = None,
        replace: bool = True,
        path_change_code: ErrorCode = ErrorCode.TRANSACTION_JOURNAL_WRITE_FAILED,
    ) -> _PathIdentity:
        payload = (
            json.dumps(journal.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        descriptor: int | None = None
        temporary: Path | None = None
        parent_identity: _PathIdentity | None = None
        try:
            parent_identity = self._raw_identity(path.parent, directory=True)
            if parent_handle is not None:
                parent_handle.atomic_replace_bytes(path.name, payload, replace=replace)
                journal_identity = self._raw_identity(path, directory=False)
                if self._raw_identity(path.parent, directory=True) != parent_identity:
                    raise OSError(errno.ELOOP, "journal parent changed during replace")
                return journal_identity
            descriptor, name = tempfile.mkstemp(
                dir=path.parent, prefix=".transaction.", suffix=".tmp"
            )
            temporary = Path(name)
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if self._raw_identity(path.parent, directory=True) != parent_identity:
                raise OSError(errno.ELOOP, "journal parent changed before replace")
            os.replace(temporary, path)
            temporary = None
            if self._raw_identity(path.parent, directory=True) != parent_identity:
                raise OSError(errno.ELOOP, "journal parent changed after replace")
            journal_identity = self._raw_identity(path, directory=False)
            self._fsync_directory(path.parent)
            if self._raw_identity(path.parent, directory=True) != parent_identity:
                raise OSError(errno.ELOOP, "journal parent changed during persistence")
            if self._raw_identity(path, directory=False) != journal_identity:
                raise OSError(errno.ELOOP, "journal changed during persistence")
            return journal_identity
        except (OSError, ValueError) as exc:
            if (
                isinstance(exc, OSError)
                and exc.errno == errno.ELOOP
                and path_change_code is not ErrorCode.TRANSACTION_JOURNAL_WRITE_FAILED
            ):
                raise self._path_identity_error(path_change_code) from exc
            if (
                parent_identity is not None
                and path_change_code is not ErrorCode.TRANSACTION_JOURNAL_WRITE_FAILED
            ):
                try:
                    parent_unchanged = (
                        self._raw_identity(path.parent, directory=True) == parent_identity
                    )
                except (OSError, RuntimeError, ValueError):
                    parent_unchanged = False
                if not parent_unchanged:
                    raise self._path_identity_error(path_change_code) from exc
            raise _error(
                ErrorCode.TRANSACTION_JOURNAL_WRITE_FAILED,
                "Transaction journal could not be written atomically.",
                "Check Vault permissions and retain the item directory for recovery.",
                retryable=True,
            ) from exc
        finally:
            if descriptor is not None:
                with suppress(OSError):
                    os.close(descriptor)
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink()

    @staticmethod
    def _read_journal(path: Path, parent_handle: ParentDirectoryHandle | None = None) -> Journal:
        try:
            payload = (
                path.read_bytes() if parent_handle is None else parent_handle.read_bytes(path.name)
            )
            return Journal.model_validate_json(payload)
        except (OSError, ValueError) as exc:
            raise _error(
                ErrorCode.TRANSACTION_JOURNAL_INVALID,
                "Transaction journal is missing or invalid.",
                "Recover the item transaction before retrying.",
                retryable=False,
            ) from exc

    @staticmethod
    def _validate_handle_shape(handle: TransactionHandle, lock: LockIdentity) -> None:
        try:
            vault = validate_output_root(lock.vault)
            lexical_item = handle.item_dir.absolute()
            lexical_staging = handle.staging_dir.absolute()
            if (
                lexical_item.parent != vault / "_items"
                or lexical_staging.parent != lexical_item
                or handle.staging_dir.name != f".staging-{handle.run_id}"
                or handle.staging_dir.parent != handle.item_dir
            ):
                raise TransactionManager._state_error(
                    "Transaction handle paths do not match their owner."
                )
            for component in (lexical_item.parent, lexical_item, lexical_staging):
                TransactionManager._reject_handle_reparse(component)
            resolved_item = handle.item_dir.absolute().resolve(strict=True)
            resolved_staging = handle.staging_dir.absolute().resolve(strict=True)
        except PipelineError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise TransactionManager._state_error(
                "Transaction handle paths are unavailable."
            ) from exc
        if resolved_item.parent != vault / "_items" or resolved_staging.parent != resolved_item:
            raise TransactionManager._state_error(
                "Transaction handle paths do not match their owner."
            )

    @staticmethod
    def _reject_handle_reparse(path: Path) -> None:
        try:
            value = path.lstat()
        except (OSError, RuntimeError, ValueError) as exc:
            raise TransactionManager._state_error(
                "Transaction handle path component is unavailable."
            ) from exc
        attributes = getattr(value, "st_file_attributes", 0)
        if path.is_symlink() or stat.S_ISLNK(value.st_mode) or bool(attributes & 0x400):
            raise TransactionManager._state_error(
                "Transaction handle path contains a symbolic link or reparse point."
            )

    @staticmethod
    def _raw_identity(path: Path, *, directory: bool) -> _PathIdentity:
        value = path.lstat()
        attributes = getattr(value, "st_file_attributes", 0)
        if path.is_symlink() or stat.S_ISLNK(value.st_mode) or bool(attributes & 0x400):
            raise OSError(errno.ELOOP, "path is a symbolic link or reparse point")
        expected_type = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected_type(value.st_mode):
            raise OSError(errno.EINVAL, "path has an unexpected filesystem type")
        return (value.st_dev, value.st_ino, value.st_mode, attributes)

    @staticmethod
    def _checked_identity(
        path: Path,
        code: ErrorCode = ErrorCode.TRANSACTION_STATE_MISMATCH,
        *,
        directory: bool = True,
    ) -> _PathIdentity:
        try:
            return TransactionManager._raw_identity(path, directory=directory)
        except (OSError, RuntimeError, ValueError) as exc:
            raise TransactionManager._path_identity_error(code) from exc

    @staticmethod
    def _require_identity(
        path: Path,
        expected: _PathIdentity,
        code: ErrorCode,
        *,
        directory: bool = True,
    ) -> None:
        actual = TransactionManager._checked_identity(path, code, directory=directory)
        if actual != expected:
            raise TransactionManager._path_identity_error(code)

    @staticmethod
    def _verify_parent_handle(handle: ParentDirectoryHandle, path: Path, code: ErrorCode) -> None:
        try:
            handle.verify_path(path)
        except (OSError, RuntimeError, ValueError) as exc:
            raise TransactionManager._path_identity_error(code) from exc

    @staticmethod
    def _require_current_handle_identities(
        handle: TransactionHandle,
        journal_path: Path,
        item_identity: _PathIdentity,
        staging_identity: _PathIdentity,
        journal_identity: _PathIdentity,
    ) -> None:
        code = ErrorCode.TRANSACTION_STATE_MISMATCH
        TransactionManager._require_identity(handle.item_dir, item_identity, code)
        TransactionManager._require_identity(handle.staging_dir, staging_identity, code)
        TransactionManager._require_identity(journal_path, journal_identity, code, directory=False)

    @staticmethod
    def _path_identity_error(code: ErrorCode) -> PipelineError:
        if code is ErrorCode.PATH_OUTSIDE_VAULT:
            return _error(
                code,
                "Vault transaction path changed during mutation.",
                "Inspect the Vault path and retry only after it is stable.",
                retryable=False,
            )
        return TransactionManager._state_error("Transaction path identity changed during mutation.")

    @staticmethod
    def _ownership_error(message: str) -> PipelineError:
        return _error(
            ErrorCode.LOCK_OWNERSHIP_MISMATCH,
            message,
            "Acquire the active Vault write lock and retry.",
            retryable=False,
        )

    @staticmethod
    def _state_error(message: str) -> PipelineError:
        return _error(
            ErrorCode.TRANSACTION_STATE_MISMATCH,
            message,
            "Recover the current item transaction before retrying.",
            retryable=False,
        )
