from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from literature_pipeline.conversion.temp_workdir import TempWorkdirOwner
from literature_pipeline.domain.contracts import (
    LockIdentity,
    RecoveryAction,
    RecoveryInspection,
    RecoveryResult,
    ReleaseResult,
)
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.locking.process_identity import ProcessIdentity, current_process_identity
from literature_pipeline.protocol.events import CleanTempDetails, CleanTempSummary
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.paths import validate_item_key, validate_output_root
from literature_pipeline.vault.transaction import Journal, TransactionManager

_REPARSE_POINT = 0x400


class CleanerLockPort(Protocol):
    def acquire(self, vault: Path, run_id: str, command: str) -> LockIdentity: ...

    def release(self, expected: LockIdentity) -> ReleaseResult: ...


class CleanerTransactionPort(Protocol):
    def inspect_recovery(
        self, item_dir: Path, lock: LockIdentity
    ) -> RecoveryInspection: ...

    def apply_recovery(
        self, inspection: RecoveryInspection, source: None, lock: LockIdentity
    ) -> RecoveryResult: ...


class _Accumulator:
    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.active: list[str] = []
        self.uncertain: list[str] = []
        self.errors: list[ErrorProblem] = []

    def result(self) -> tuple[CleanTempSummary, CleanTempDetails]:
        return (
            CleanTempSummary(
                deleted_count=len(self.deleted),
                skipped_active_count=len(self.active),
                skipped_uncertain_count=len(self.uncertain),
                failed_count=len(self.errors),
            ),
            CleanTempDetails(
                deleted=self.deleted,
                skipped_active=self.active,
                skipped_uncertain=self.uncertain,
                errors=self.errors,
            ),
        )


class Cleaner:
    def __init__(
        self,
        *,
        now: Callable[[], datetime] | None = None,
        process_identity: Callable[[int], ProcessIdentity] | None = None,
        minimum_age: timedelta = timedelta(hours=1),
        generated_valid: Callable[[Path], bool] | None = None,
        write_lock: CleanerLockPort | None = None,
        transactions: CleanerTransactionPort | None = None,
        before_second_owner_read: Callable[[Path], None] | None = None,
        before_identity_bound_remove: Callable[[Path], None] | None = None,
    ) -> None:
        self._now = now or (lambda: datetime.now(UTC))
        self._process_identity = process_identity or current_process_identity
        self._minimum_age = minimum_age
        self._generated_valid = generated_valid or (lambda _path: False)
        self._write_lock = write_lock
        self._transactions = transactions or TransactionManager(
            validate_generated=self._generated_valid
        )
        self._before_second_owner_read = before_second_owner_read
        self._before_identity_bound_remove = before_identity_bound_remove

    def clean(
        self,
        vault: Path,
        *,
        run_id: str,
        temp_root: Path | None = None,
    ) -> tuple[CleanTempSummary, CleanTempDetails]:
        if self._write_lock is None:
            raise PipelineError(
                ErrorProblem(
                    code=ErrorCode.LOCK_ACQUISITION_FAILED,
                    message="Clean-temp requires a write lock service.",
                    suggestion="Configure the application-state write lock and retry.",
                    retryable=False,
                )
            )
        canonical = validate_output_root(vault)
        lock = self._write_lock.acquire(canonical, run_id, "clean-temp")
        try:
            temp_result = self.clean_temp_roots(temp_root)
            vault_result = self.clean_transaction_residues(canonical, lock)
            result = self._merge(temp_result, vault_result)
        finally:
            release = self._write_lock.release(lock)
            if not release.released:
                assert release.error is not None
                raise PipelineError(release.error)
        return result

    def clean_temp_roots(
        self, temp_root: Path | None = None
    ) -> tuple[CleanTempSummary, CleanTempDetails]:
        accumulator = _Accumulator()
        base = (Path(tempfile.gettempdir()) if temp_root is None else temp_root).absolute()
        namespace = base / "literature-pipeline"
        if not namespace.exists() and not os.path.lexists(namespace):
            return accumulator.result()
        if self._is_link_or_reparse(namespace):
            accumulator.uncertain.append(str(namespace))
            return accumulator.result()
        try:
            resolved_base = base.resolve(strict=True)
            resolved_namespace = namespace.resolve(strict=True)
            if resolved_namespace.parent != resolved_base:
                accumulator.uncertain.append(str(namespace))
                return accumulator.result()
            with ParentDirectoryHandle.open(namespace) as namespace_handle:
                for name in namespace_handle.list_names():
                    run = namespace / name
                    self._classify_temp_run(run, namespace_handle, accumulator)
        except (OSError, RuntimeError, ValueError):
            accumulator.errors.append(self._cleanup_error())
        return accumulator.result()

    def _classify_temp_run(
        self,
        run: Path,
        namespace_handle: ParentDirectoryHandle,
        accumulator: _Accumulator,
    ) -> None:
        try:
            resolved_parent = run.parent.resolve(strict=True)
            if self._is_link_or_reparse(run) or run.resolve(strict=True).parent != resolved_parent:
                accumulator.uncertain.append(str(run))
                return
            original_directory_identity = namespace_handle.child_identity(run.name)
            first_payload, first_file_identity = self._read_owner(run)
            first = TempWorkdirOwner.model_validate_json(first_payload)
            if first.run_id != run.name:
                accumulator.uncertain.append(str(run))
                return
            if self._now().astimezone(UTC) - first.created_at < self._minimum_age:
                accumulator.uncertain.append(str(run))
                return
            process = self._process_identity(first.pid)
            if process.started_at == first.process_started_at:
                accumulator.active.append(str(run))
                return
            if self._before_second_owner_read is not None:
                self._before_second_owner_read(run / ".owner.json")
            second_payload, second_file_identity = self._read_owner(run)
            third_payload, third_file_identity = self._read_owner(run)
            if not (
                (first_payload, first_file_identity)
                == (second_payload, second_file_identity)
                == (third_payload, third_file_identity)
            ):
                accumulator.uncertain.append(str(run))
                return
            if original_directory_identity != namespace_handle.child_identity(run.name):
                accumulator.uncertain.append(str(run))
                return
            if original_directory_identity != namespace_handle.child_identity(run.name):
                accumulator.uncertain.append(str(run))
                return
            if self._before_identity_bound_remove is not None:
                self._before_identity_bound_remove(run)
            namespace_handle.remove_tree_if_identity(
                run.name, original_directory_identity
            )
            accumulator.deleted.append(str(run))
        except PipelineError as exc:
            cause = exc.__cause__
            if cause is not None and cause.__class__.__name__ == "NoSuchProcess":
                self._delete_after_stale_process(
                    run,
                    namespace_handle,
                    accumulator,
                    original_owner=(first_payload, first_file_identity),
                    original_directory_identity=original_directory_identity,
                )
            else:
                accumulator.uncertain.append(str(run))
        except (OSError, RuntimeError, ValueError):
            accumulator.uncertain.append(str(run))

    def _delete_after_stale_process(
        self,
        run: Path,
        namespace_handle: ParentDirectoryHandle,
        accumulator: _Accumulator,
        *,
        original_owner: tuple[bytes, tuple[int, ...]],
        original_directory_identity: tuple[int, ...],
    ) -> None:
        try:
            first = self._read_owner(run)
            second = self._read_owner(run)
            if original_owner != first or first != second:
                accumulator.uncertain.append(str(run))
                return
            if original_directory_identity != namespace_handle.child_identity(run.name):
                accumulator.uncertain.append(str(run))
                return
            if original_directory_identity != namespace_handle.child_identity(run.name):
                accumulator.uncertain.append(str(run))
                return
            if self._before_identity_bound_remove is not None:
                self._before_identity_bound_remove(run)
            namespace_handle.remove_tree_if_identity(
                run.name, original_directory_identity
            )
            accumulator.deleted.append(str(run))
        except (OSError, RuntimeError, ValueError):
            accumulator.uncertain.append(str(run))

    @staticmethod
    def _read_owner(run: Path) -> tuple[bytes, tuple[int, ...]]:
        with ParentDirectoryHandle.open(run) as handle:
            return handle.read_bytes_with_identity(".owner.json")

    def clean_transaction_residues(
        self, vault: Path, lock: LockIdentity
    ) -> tuple[CleanTempSummary, CleanTempDetails]:
        accumulator = _Accumulator()
        items = vault / "_items"
        if not items.is_dir() or self._is_link_or_reparse(items):
            return accumulator.result()
        try:
            with ParentDirectoryHandle.open(items) as items_handle:
                for item_name in items_handle.list_names():
                    item = items / item_name
                    try:
                        validate_item_key(item_name)
                        self._clean_item_residue(item, lock, accumulator)
                    except (OSError, RuntimeError, ValueError, PipelineError):
                        accumulator.uncertain.append(str(item))
        except OSError:
            accumulator.errors.append(self._cleanup_error())
        return accumulator.result()

    def _clean_item_residue(
        self,
        item: Path,
        lock: LockIdentity,
        accumulator: _Accumulator,
    ) -> None:
        if self._is_link_or_reparse(item):
            accumulator.uncertain.append(str(item))
            return
        journal_path = item / ".transaction.json"
        if not journal_path.is_file():
            residue = tuple(item.glob(".staging-*")) + tuple(item.glob(".backup-*"))
            if residue:
                accumulator.uncertain.append(str(item))
            return
        with ParentDirectoryHandle.open(item) as handle:
            payload = handle.read_bytes(".transaction.json")
        journal = Journal.model_validate_json(payload)
        inspection = self._transactions.inspect_recovery(item, lock)
        if (
            journal.state.value != "completed"
            or inspection.journal_state != journal.state
            or not inspection.generated_valid
            or inspection.safe_action is not RecoveryAction.VALIDATE_COMPLETED
        ):
            accumulator.uncertain.append(str(item))
            return
        candidates = tuple(
            path
            for path in (
                item / journal.staging_dir if journal.staging_dir else None,
                item / journal.backup_dir if journal.backup_dir else None,
            )
            if path is not None and path.exists()
        )
        result = self._transactions.apply_recovery(inspection, None, lock)
        if result.action is not RecoveryAction.VALIDATE_COMPLETED:
            accumulator.uncertain.append(str(item))
            return
        accumulator.deleted.extend(str(path) for path in candidates if not path.exists())

    @staticmethod
    def _merge(
        *results: tuple[CleanTempSummary, CleanTempDetails],
    ) -> tuple[CleanTempSummary, CleanTempDetails]:
        summaries = [result[0] for result in results]
        details = [result[1] for result in results]
        return (
            CleanTempSummary(
                deleted_count=sum(value.deleted_count for value in summaries),
                skipped_active_count=sum(value.skipped_active_count for value in summaries),
                skipped_uncertain_count=sum(value.skipped_uncertain_count for value in summaries),
                failed_count=sum(value.failed_count for value in summaries),
            ),
            CleanTempDetails(
                deleted=[path for value in details for path in value.deleted],
                skipped_active=[path for value in details for path in value.skipped_active],
                skipped_uncertain=[path for value in details for path in value.skipped_uncertain],
                errors=[error for value in details for error in value.errors],
            ),
        )

    @staticmethod
    def _is_link_or_reparse(path: Path) -> bool:
        value = path.lstat()
        return stat.S_ISLNK(value.st_mode) or bool(
            getattr(value, "st_file_attributes", 0) & _REPARSE_POINT
        )

    @staticmethod
    def _cleanup_error() -> ErrorProblem:
        return ErrorProblem(
            code=ErrorCode.INTERNAL_ERROR,
            message="A cleanup candidate could not be processed safely.",
            suggestion="Inspect the redacted application log and retained residue.",
            retryable=False,
        )
