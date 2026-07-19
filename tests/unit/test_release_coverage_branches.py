from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from literature_pipeline.domain.contracts import (
    JournalState,
    LockProcessState,
    TransactionOperation,
)
from literature_pipeline.domain.errors import ErrorCode, PipelineError, WarningCode
from literature_pipeline.locking import write_lock
from literature_pipeline.locking.write_lock import SimpleWriteLock, _LockMetadata
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.transaction import (
    Journal,
    TransactionManager,
)
from literature_pipeline.vault.transaction import (
    _LockMetadata as TransactionLockMetadata,
)


def test_write_lock_defensive_validation_and_empty_inspection(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        write_lock._required_posix_guard_flag("definitely_missing_flag")
    with pytest.raises(ValidationError):
        _LockMetadata(
            vault=str(tmp_path),
            run_id="run",
            pid=1,
            process_started_at=datetime.now(),
            lock_created_at=datetime.now(UTC),
            command="convert",
        )
    service = SimpleWriteLock(tmp_path / "state")
    missing_vault = tmp_path / "missing-vault"
    with pytest.raises(PipelineError) as exc:
        service.lock_path(missing_vault)
    assert exc.value.problem.code is ErrorCode.VAULT_NOT_ACCESSIBLE

    vault = tmp_path / "vault"
    vault.mkdir()
    service._lock_dir.mkdir(parents=True)
    inspection = service.inspect(vault)
    assert inspection.exists is False
    assert inspection.process_state is LockProcessState.MISSING
    assert service.clear_stale(vault).status.value == "no_lock"


def test_write_lock_maps_acquire_io_and_closes_open_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    service = SimpleWriteLock(tmp_path / "state")
    original_fdopen = os.fdopen
    original_close = os.close
    failed_descriptors: list[int] = []
    closed_descriptors: list[int] = []

    def fail_lock_fdopen(descriptor: int, mode: str):
        if mode == "wb":
            failed_descriptors.append(descriptor)
            raise OSError("write setup failed")
        return original_fdopen(descriptor, mode)

    monkeypatch.setattr(os, "fdopen", fail_lock_fdopen)
    monkeypatch.setattr(
        os,
        "close",
        lambda descriptor: (
            closed_descriptors.append(descriptor),
            original_close(descriptor),
        )[-1],
    )
    with pytest.raises(PipelineError) as exc:
        service.acquire(vault, "run", "convert")
    assert exc.value.problem.code is ErrorCode.LOCK_ACQUISITION_FAILED
    assert len(failed_descriptors) == 1
    assert failed_descriptors[0] in closed_descriptors


def test_write_lock_release_disappearance_and_conservative_clear_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    service = SimpleWriteLock(tmp_path / "state")
    identity = service.acquire(vault, "run", "convert")
    original_remove = ParentDirectoryHandle.remove_file_if_identity
    monkeypatch.setattr(
        ParentDirectoryHandle,
        "remove_file_if_identity",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError()),
    )
    result = service.release(identity)
    assert result.warning is not None
    assert result.warning.code is WarningCode.LOCK_ALREADY_MISSING
    monkeypatch.setattr(ParentDirectoryHandle, "remove_file_if_identity", original_remove)
    identity.lock_path.unlink()

    identity = service.acquire(vault, "second", "convert")
    snapshot = service._read_snapshot(identity.lock_path)
    mocker.patch.object(service, "_process_state", return_value=LockProcessState.UNCERTAIN)
    uncertain = service._clear_stale_guarded(identity.lock_path)
    assert uncertain.code is ErrorCode.PROCESS_IDENTITY_UNAVAILABLE
    mocker.patch.object(service, "_process_state", return_value=LockProcessState.STALE)
    mocker.patch.object(
        service,
        "_read_snapshot",
        side_effect=[snapshot, FileNotFoundError()],
    )
    changed = service._clear_stale_guarded(identity.lock_path)
    assert changed.code is ErrorCode.LOCK_CHANGED_DURING_CLEANUP
    identity.lock_path.unlink()


def test_transaction_validation_and_identity_failure_branches(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        Journal(
            run_id="run",
            operation=TransactionOperation.FULL_CONVERSION,
            state=JournalState.STAGING_CREATED,
            had_previous_generated=False,
            started_at=datetime.now(),
        )
    with pytest.raises(ValidationError):
        TransactionLockMetadata(
            schema_version=1,
            vault=str(tmp_path),
            run_id="run",
            pid=1,
            process_started_at=datetime.now(),
        )
    metadata = TransactionLockMetadata(
        schema_version=1,
        vault=str(tmp_path),
        run_id="run",
        pid=1,
        process_started_at=datetime.now(UTC),
    )
    assert metadata.model_dump(mode="json")["process_started_at"].endswith("Z")
    manager = TransactionManager()
    assert manager._validate_generated_output(tmp_path / "missing") is False
    with pytest.raises(PipelineError) as exc:
        manager._read_journal(tmp_path / "missing-journal.json")
    assert exc.value.problem.code is ErrorCode.TRANSACTION_JOURNAL_INVALID
    with pytest.raises(OSError):
        manager._raw_identity(tmp_path, directory=False)
    with pytest.raises(PipelineError) as exc:
        manager._checked_identity(tmp_path / "missing")
    assert exc.value.problem.code is ErrorCode.TRANSACTION_STATE_MISMATCH
    path_error = manager._path_identity_error(ErrorCode.PATH_OUTSIDE_VAULT)
    assert path_error.problem.code is ErrorCode.PATH_OUTSIDE_VAULT


def test_transaction_begin_rejects_vault_run_and_ambiguous_evidence(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    other_vault = tmp_path / "other"
    vault.mkdir()
    other_vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "run", "convert")
    manager = TransactionManager()
    try:
        with pytest.raises(PipelineError) as exc:
            manager.begin(
                other_vault,
                "ABCD2345",
                "run",
                TransactionOperation.FULL_CONVERSION,
                identity,
            )
        assert exc.value.problem.code is ErrorCode.LOCK_OWNERSHIP_MISMATCH
        with pytest.raises(PipelineError) as exc:
            manager.begin(
                vault,
                "ABCD2345",
                "other-run",
                TransactionOperation.FULL_CONVERSION,
                identity,
            )
        assert exc.value.problem.code is ErrorCode.LOCK_OWNERSHIP_MISMATCH

        item = vault / "_items" / "ABCD2345"
        item.mkdir(parents=True)
        (item / ".transaction.recovery-one.json").write_text("{}", encoding="utf-8")
        (item / ".transaction.completed-invalid-two.json").write_text("{}", encoding="utf-8")
        with pytest.raises(PipelineError) as exc:
            manager.begin(
                vault,
                "ABCD2345",
                "run",
                TransactionOperation.FULL_CONVERSION,
                identity,
            )
        assert exc.value.problem.code is ErrorCode.TRANSACTION_STATE_MISMATCH
    finally:
        locks.release(identity)
