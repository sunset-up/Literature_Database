from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NamedTuple

from pydantic import field_serializer, field_validator

from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.contracts import (
    LockIdentity,
    LockInspection,
    LockProcessState,
    ReleaseResult,
    StaleLockClearResult,
    StaleLockStatus,
    StaleLockSuccessCode,
)
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.locking.process_identity import current_process_identity
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

if os.name == "posix":
    import fcntl


_GUARD_MAP_LOCK = threading.Lock()
_GUARD_LOCKS: dict[str, threading.RLock] = {}


def _required_posix_guard_flag(name: str) -> int:
    value = getattr(os, name, None)
    if not isinstance(value, int) or value == 0:
        raise OSError(errno.ENOTSUP, f"required POSIX guard capability {name} is unavailable")
    return value


def _problem(code: ErrorCode, message: str, *, retryable: bool = False) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=code,
            message=message,
            suggestion="Inspect the application-state write lock and retry when safe.",
            retryable=retryable,
        )
    )


class _LockMetadata(StrictModel):
    schema_version: Literal[1] = 1
    vault: str
    run_id: str
    pid: int
    process_started_at: datetime
    lock_created_at: datetime
    command: str

    @field_validator("process_started_at", "lock_created_at")
    @classmethod
    def normalize_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("lock timestamps must be timezone-aware")
        return value.astimezone(UTC)

    @field_serializer("process_started_at", "lock_created_at")
    def serialize_timestamp(self, value: datetime) -> str:
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


class _Snapshot(NamedTuple):
    metadata: _LockMetadata
    identity: tuple[int, ...]
    payload: bytes


class SimpleWriteLock:
    def __init__(self, state_dir: Path) -> None:
        self._lock_dir = state_dir / "literature-pipeline" / "locks"

    @staticmethod
    def _canonical_vault(vault: Path) -> Path:
        try:
            return vault.absolute().resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise _problem(ErrorCode.VAULT_NOT_ACCESSIBLE, "Vault path is unavailable.") from exc

    def lock_path(self, vault: Path) -> Path:
        canonical = self._canonical_vault(vault)
        digest = hashlib.sha256(str(canonical).encode("utf-8")).hexdigest()
        return self._lock_dir / f"{digest}.lock"

    def acquire(self, vault: Path, run_id: str, command: str) -> LockIdentity:
        canonical = self._canonical_vault(vault)
        path = self.lock_path(canonical)
        with self._operation_guard(self._guard_path(path)):
            return self._acquire_guarded(canonical, path, run_id, command)

    def _acquire_guarded(
        self,
        canonical: Path,
        path: Path,
        run_id: str,
        command: str,
    ) -> LockIdentity:
        process = current_process_identity()
        metadata = _LockMetadata(
            vault=str(canonical),
            run_id=run_id,
            pid=process.pid,
            process_started_at=process.started_at,
            lock_created_at=datetime.now(UTC),
            command=command,
        )
        payload = (
            json.dumps(metadata.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        descriptor: int | None = None
        try:
            self._lock_dir.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            identity = self._read_snapshot(path).identity
        except FileExistsError as exc:
            raise _problem(
                ErrorCode.WRITE_TASK_ALREADY_RUNNING,
                "Another write task already owns this Vault lock.",
            ) from exc
        except OSError as exc:
            raise _problem(
                ErrorCode.LOCK_ACQUISITION_FAILED,
                "The Vault write lock could not be acquired.",
                retryable=True,
            ) from exc
        finally:
            if descriptor is not None:
                with suppress(OSError):
                    os.close(descriptor)
        return LockIdentity(
            vault=canonical,
            lock_path=path,
            run_id=run_id,
            pid=process.pid,
            process_started_at=process.started_at,
            file_identity=self._identity_token(identity),
        )

    def release(self, expected: LockIdentity) -> ReleaseResult:
        path = expected.lock_path
        with self._operation_guard(self._guard_path(path)):
            return self._release_guarded(expected, path)

    def _release_guarded(self, expected: LockIdentity, path: Path) -> ReleaseResult:
        try:
            snapshot = self._read_snapshot(path)
        except FileNotFoundError:
            return ReleaseResult(
                released=True,
                warning=WarningProblem(
                    code=WarningCode.LOCK_ALREADY_MISSING,
                    message="The owned write lock was already missing.",
                    suggestion="Check for external cleanup or application-state changes.",
                ),
            )
        metadata = snapshot.metadata
        if (
            metadata.run_id != expected.run_id
            or metadata.pid != expected.pid
            or metadata.process_started_at != expected.process_started_at.astimezone(UTC)
            or Path(metadata.vault).resolve(strict=True) != expected.vault.resolve(strict=True)
            or self._identity_token(snapshot.identity) != expected.file_identity
        ):
            raise _problem(
                ErrorCode.LOCK_OWNERSHIP_MISMATCH,
                "Write lock ownership changed before release.",
            )
        try:
            with ParentDirectoryHandle.open(path.parent) as parent:
                parent.remove_file_if_identity(path.name, snapshot.identity)
        except FileNotFoundError:
            return ReleaseResult(
                released=True,
                warning=WarningProblem(
                    code=WarningCode.LOCK_ALREADY_MISSING,
                    message="The owned write lock disappeared during release.",
                    suggestion="Check application-state changes.",
                ),
            )
        except OSError as exc:
            try:
                changed = self._read_snapshot(path).identity != snapshot.identity
            except (FileNotFoundError, PipelineError):
                changed = True
            if changed:
                raise _problem(
                    ErrorCode.LOCK_OWNERSHIP_MISMATCH,
                    "Write lock changed at the release boundary.",
                ) from exc
            raise _problem(
                ErrorCode.LOCK_CLEAR_FAILED,
                "The owned write lock could not be removed.",
            ) from exc
        return ReleaseResult(released=True)

    def inspect(self, vault: Path) -> LockInspection:
        path = self.lock_path(vault)
        try:
            snapshot = self._read_snapshot(path)
        except FileNotFoundError:
            return LockInspection(
                exists=False,
                valid_metadata=False,
                process_state=LockProcessState.MISSING,
            )
        except PipelineError:
            return LockInspection(
                exists=True,
                valid_metadata=False,
                process_state=LockProcessState.UNCERTAIN,
            )
        state = self._process_state(snapshot.metadata)
        return LockInspection(
            exists=True,
            valid_metadata=True,
            process_state=state,
            run_id=snapshot.metadata.run_id,
            pid=snapshot.metadata.pid,
        )

    def clear_stale(self, vault: Path) -> StaleLockClearResult:
        path = self.lock_path(vault)
        with self._operation_guard(self._guard_path(path)):
            return self._clear_stale_guarded(path)

    def _clear_stale_guarded(self, path: Path) -> StaleLockClearResult:
        try:
            first = self._read_snapshot(path)
        except FileNotFoundError:
            return StaleLockClearResult(status=StaleLockStatus.NO_LOCK)
        except PipelineError:
            return StaleLockClearResult(
                status=StaleLockStatus.UNCERTAIN,
                code=ErrorCode.LOCK_METADATA_INVALID,
            )
        process_state = self._process_state(first.metadata)
        if process_state is LockProcessState.RUNNING:
            return StaleLockClearResult(
                status=StaleLockStatus.ACTIVE_LOCK,
                code=ErrorCode.WRITE_TASK_ALREADY_RUNNING,
            )
        if process_state is LockProcessState.UNCERTAIN:
            return StaleLockClearResult(
                status=StaleLockStatus.UNCERTAIN,
                code=ErrorCode.PROCESS_IDENTITY_UNAVAILABLE,
            )
        try:
            second = self._read_snapshot(path)
        except (FileNotFoundError, PipelineError):
            return StaleLockClearResult(
                status=StaleLockStatus.UNCERTAIN,
                code=ErrorCode.LOCK_CHANGED_DURING_CLEANUP,
            )
        if first != second:
            return StaleLockClearResult(
                status=StaleLockStatus.UNCERTAIN,
                code=ErrorCode.LOCK_CHANGED_DURING_CLEANUP,
            )
        try:
            with ParentDirectoryHandle.open(path.parent) as parent:
                parent.remove_file_if_identity(path.name, second.identity)
        except OSError:
            try:
                changed = self._read_snapshot(path).identity != second.identity
            except (FileNotFoundError, PipelineError):
                changed = True
            if changed:
                return StaleLockClearResult(
                    status=StaleLockStatus.UNCERTAIN,
                    code=ErrorCode.LOCK_CHANGED_DURING_CLEANUP,
                )
            return StaleLockClearResult(
                status=StaleLockStatus.UNCERTAIN,
                code=ErrorCode.LOCK_CLEAR_FAILED,
            )
        return StaleLockClearResult(
            status=StaleLockStatus.STALE_LOCK_CLEARED,
            code=StaleLockSuccessCode.STALE_WRITE_LOCK_CLEARED,
        )

    @staticmethod
    def _guard_path(lock_path: Path) -> Path:
        return lock_path.with_suffix(".guard")

    @contextmanager
    def _operation_guard(self, guard_path: Path) -> Iterator[None]:
        self._lock_dir.mkdir(parents=True, exist_ok=True)
        key = str(guard_path.absolute())
        with _GUARD_MAP_LOCK:
            thread_lock = _GUARD_LOCKS.setdefault(key, threading.RLock())
        with thread_lock:
            if os.name == "posix":
                flags = (
                    _required_posix_guard_flag("O_CREAT")
                    | _required_posix_guard_flag("O_RDWR")
                    | _required_posix_guard_flag("O_NOFOLLOW")
                )
            else:
                flags = os.O_CREAT | os.O_RDWR
            descriptor = os.open(guard_path, flags, 0o600)
            try:
                if os.name == "posix":
                    value = os.fstat(descriptor)
                    if not stat.S_ISREG(value.st_mode):
                        raise OSError("operation guard is not a regular file")
                    fcntl.flock(descriptor, fcntl.LOCK_EX)  # type: ignore[attr-defined]
                yield
            finally:
                if os.name == "posix":
                    fcntl.flock(descriptor, fcntl.LOCK_UN)  # type: ignore[attr-defined]
                os.close(descriptor)

    @staticmethod
    def _process_state(metadata: _LockMetadata) -> LockProcessState:
        try:
            current = current_process_identity(metadata.pid)
        except PipelineError as exc:
            cause = exc.__cause__
            if cause is not None and cause.__class__.__name__ == "NoSuchProcess":
                return LockProcessState.STALE
            return LockProcessState.UNCERTAIN
        return (
            LockProcessState.RUNNING
            if current.started_at == metadata.process_started_at
            else LockProcessState.STALE
        )

    def _read_snapshot(self, path: Path) -> _Snapshot:
        try:
            with ParentDirectoryHandle.open(path.parent) as parent:
                payload, identity = parent.read_bytes_with_identity(path.name)
            metadata = _LockMetadata.model_validate_json(payload)
        except FileNotFoundError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise _problem(
                ErrorCode.LOCK_METADATA_INVALID,
                "Write lock metadata is invalid.",
            ) from exc
        return _Snapshot(metadata, identity, payload)

    @staticmethod
    def _identity_token(identity: tuple[int, ...]) -> str:
        return ":".join(str(part) for part in identity)
