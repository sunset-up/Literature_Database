from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from pydantic import field_serializer, field_validator

from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.contracts import (
    JournalState,
    LockIdentity,
    TransactionHandle,
    TransactionOperation,
)
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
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
    schema_version: Literal[1] = 1
    run_id: str
    operation: TransactionOperation
    state: JournalState
    staging_dir: str | None = None
    had_previous_generated: bool


class _LockMetadata(StrictModel):
    schema_version: Literal[1]
    vault: str
    run_id: str
    pid: int
    process_started_at: datetime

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
    def begin(
        self,
        vault: Path,
        item_key: str,
        run_id: str,
        operation: TransactionOperation,
        lock: LockIdentity,
    ) -> TransactionHandle:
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
                    journal = Journal(
                        run_id=run_id,
                        operation=operation,
                        state=JournalState.STAGING_CREATED,
                        staging_dir=staging_name,
                        had_previous_generated=had_previous_generated,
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
                        journal.model_copy(update={"state": JournalState.STAGING_VALIDATED}),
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

    def _verify_lock(self, lock: LockIdentity) -> None:
        if lock.file_identity is None:
            raise self._ownership_error("Write lock has no file identity.")
        try:
            lock_stat = lock.lock_path.lstat()
            attributes = getattr(lock_stat, "st_file_attributes", 0)
            if (
                lock.lock_path.is_symlink()
                or stat.S_ISLNK(lock_stat.st_mode)
                or bool(attributes & 0x400)
            ):
                raise ValueError("lock path is a symbolic link or reparse point")
            raw = lock.lock_path.read_bytes()
            metadata = _LockMetadata.model_validate_json(raw)
            actual_identity = self._file_identity(lock.lock_path)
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
            or actual_identity != lock.file_identity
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
