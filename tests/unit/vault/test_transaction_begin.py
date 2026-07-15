import errno
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from literature_pipeline.domain.contracts import (
    JournalState,
    LockIdentity,
    TransactionHandle,
    TransactionOperation,
)
from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.vault.transaction import Journal, TransactionManager


def _file_identity(path: Path) -> str:
    value = path.stat()
    return f"{value.st_dev}:{value.st_ino}:{value.st_size}:{value.st_mtime_ns}"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    path = tmp_path / "vault"
    path.mkdir()
    return path


@pytest.fixture
def lock(vault: Path) -> LockIdentity:
    lock_path = vault / ".literature-pipeline.lock"
    started = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
    lock_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "vault": str(vault.resolve()),
                "run_id": "r1",
                "pid": 42,
                "process_started_at": "2026-01-02T03:04:05.678901Z",
            }
        ),
        encoding="utf-8",
    )
    return LockIdentity(
        vault=vault.resolve(),
        lock_path=lock_path,
        run_id="r1",
        pid=42,
        process_started_at=started,
        file_identity=_file_identity(lock_path),
    )


@pytest.fixture
def transaction_manager() -> TransactionManager:
    return TransactionManager()


def test_begin_creates_item_root_for_first_import(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity
) -> None:
    item_dir = vault / "_items" / "ABCD2345"
    assert not item_dir.exists()
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    assert item_dir.is_dir()
    assert (item_dir / ".transaction.json").is_file()
    assert handle == TransactionHandle(
        run_id="r1",
        operation=TransactionOperation.FULL_CONVERSION,
        item_dir=item_dir,
        staging_dir=item_dir / ".staging-r1",
        had_previous_generated=False,
    )
    assert handle.staging_dir.is_dir()


def test_begin_records_previous_generated(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity
) -> None:
    item_dir = vault / "_items" / "ABCD2345"
    (item_dir / "generated").mkdir(parents=True)
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.METADATA_REFRESH, lock
    )
    assert handle.had_previous_generated is True
    journal = Journal.model_validate_json((item_dir / ".transaction.json").read_bytes())
    assert journal.had_previous_generated is True


def test_begin_writes_journal_before_creating_staging(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity, mocker
) -> None:
    item_dir = vault / "_items" / "ABCD2345"
    original_mkdir = transaction_manager._mkdir_staging

    def assert_journal_then_mkdir(path: Path, parent_handle):
        assert (item_dir / ".transaction.json").is_file()
        return original_mkdir(path, parent_handle)

    mocker.patch.object(
        transaction_manager, "_mkdir_staging", side_effect=assert_journal_then_mkdir
    )
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    assert handle.staging_dir == item_dir / ".staging-r1"


def test_begin_staging_mkdir_failure_keeps_recovery_evidence(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity, mocker
) -> None:
    item_dir = vault / "_items" / "ABCD2345"
    mocker.patch.object(transaction_manager, "_mkdir_staging", side_effect=OSError("disk"))
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.OUTPUT_ROOT_NOT_WRITABLE
    assert (item_dir / ".transaction.json").is_file()
    assert not (item_dir / ".staging-r1").exists()


def test_journal_write_failure_keeps_empty_item_root_and_no_staging(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity, mocker
) -> None:
    item_dir = vault / "_items" / "ABCD2345"
    mocker.patch(
        "literature_pipeline.vault.transaction.ParentDirectoryHandle.atomic_replace_bytes",
        side_effect=OSError("disk"),
    )
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.TRANSACTION_JOURNAL_WRITE_FAILED
    assert item_dir.is_dir()
    assert list(item_dir.iterdir()) == []


def test_failed_replace_preserves_previous_journal(
    transaction_manager: TransactionManager, tmp_path: Path, mocker
) -> None:
    path = tmp_path / ".transaction.json"
    old = Journal(
        run_id="r1",
        operation=TransactionOperation.FULL_CONVERSION,
        state=JournalState.STAGING_CREATED,
        staging_dir=".staging-r1",
        had_previous_generated=False,
    )
    transaction_manager._write_journal(path, old)
    mocker.patch("literature_pipeline.vault.transaction.os.replace", side_effect=OSError("disk"))
    with pytest.raises(PipelineError):
        transaction_manager._write_journal(
            path, old.model_copy(update={"state": JournalState.STAGING_VALIDATED})
        )
    assert Journal.model_validate_json(path.read_bytes()).state is JournalState.STAGING_CREATED


def test_begin_rejects_active_journal(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity
) -> None:
    transaction_manager.begin(vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock)
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.TRANSACTION_RECOVERY_REQUIRED


def test_begin_reuses_empty_item_root(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity
) -> None:
    (vault / "_items" / "ABCD2345").mkdir(parents=True)
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    assert handle.staging_dir.is_dir()


def test_begin_rejects_run_id_that_cannot_name_exact_staging(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity
) -> None:
    for run_id in ("", ".", "..", "../r1", "a/b", r"a\b", "C:r1"):
        with pytest.raises(PipelineError) as exc_info:
            transaction_manager.begin(
                vault, "ABCD2345", run_id, TransactionOperation.FULL_CONVERSION, lock
            )
        assert exc_info.value.problem.code in {
            ErrorCode.INVALID_REQUEST,
            ErrorCode.LOCK_OWNERSHIP_MISMATCH,
        }


@pytest.mark.parametrize("field", ["run_id", "pid", "process_started_at", "vault"])
def test_begin_rejects_lock_metadata_mismatch(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity, field: str
) -> None:
    metadata = json.loads(lock.lock_path.read_text(encoding="utf-8"))
    metadata[field] = {
        "run_id": "other",
        "pid": 99,
        "process_started_at": "2020-01-01T00:00:00Z",
        "vault": str(vault.parent),
    }[field]
    lock.lock_path.write_text(json.dumps(metadata), encoding="utf-8")
    lock = lock.model_copy(update={"file_identity": _file_identity(lock.lock_path)})
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.LOCK_OWNERSHIP_MISMATCH


def test_begin_rejects_lock_file_identity_mismatch(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity
) -> None:
    lock = lock.model_copy(update={"file_identity": "different"})
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.LOCK_OWNERSHIP_MISMATCH


def test_begin_rejects_lock_without_file_identity(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
) -> None:
    lock = lock.model_copy(update={"file_identity": None})
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.LOCK_OWNERSHIP_MISMATCH


def test_begin_rejects_lock_path_symlink(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
) -> None:
    target = lock.lock_path.with_name("real-lock")
    lock.lock_path.replace(target)
    try:
        lock.lock_path.symlink_to(target)
    except OSError:
        pytest.skip("file symlinks unavailable")
    lock = lock.model_copy(update={"file_identity": _file_identity(lock.lock_path)})
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.LOCK_OWNERSHIP_MISMATCH


def test_begin_checks_lock_path_is_not_symlink(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
    mocker,
) -> None:
    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    mocker.patch.object(
        ParentDirectoryHandle,
        "read_bytes_with_identity",
        autospec=True,
        side_effect=OSError(errno.ELOOP, "lock is a symlink"),
    )
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.LOCK_OWNERSHIP_MISMATCH


def test_begin_validates_lock_before_vault(
    transaction_manager: TransactionManager, tmp_path: Path, lock: LockIdentity
) -> None:
    lock.lock_path.unlink()
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            tmp_path / "missing", "BAD", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.LOCK_OWNERSHIP_MISMATCH


def test_item_root_mkdir_failure_maps_to_output_not_writable(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity, mocker
) -> None:
    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    original = ParentDirectoryHandle.mkdir_child

    def fail_item(parent, name: str, *, exist_ok: bool):
        if name == "ABCD2345":
            raise PermissionError("denied")
        return original(parent, name, exist_ok=exist_ok)

    mocker.patch.object(ParentDirectoryHandle, "mkdir_child", autospec=True, side_effect=fail_item)
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.OUTPUT_ROOT_NOT_WRITABLE


@pytest.mark.parametrize("swapped_name", ["_items"])
def test_begin_rejects_directory_replaced_immediately_after_mkdir(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
    mocker,
    swapped_name: str,
) -> None:
    original = transaction_manager._mkdir_output

    def replace_after_mkdir(path: Path, parent_handle):
        result = original(path, parent_handle)
        if path.name == swapped_name:
            displaced = path.with_name(f"{path.name}-displaced")
            path.replace(displaced)
            path.mkdir()
        return result

    mocker.patch.object(transaction_manager, "_mkdir_output", side_effect=replace_after_mkdir)
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.PATH_OUTSIDE_VAULT
    redirected_item = vault / "_items" / "ABCD2345"
    assert not (redirected_item / ".transaction.json").exists()
    assert not (redirected_item / ".staging-r1").exists()


def test_begin_rejects_item_replaced_after_journal_write_before_staging(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
    mocker,
) -> None:
    def replace_after_write(path: Path, journal: Journal, **kwargs) -> None:
        item = path.parent
        try:
            item.replace(item.with_name("ABCD2345-displaced"))
        except PermissionError as exc:
            raise transaction_manager._path_identity_error(ErrorCode.PATH_OUTSIDE_VAULT) from exc
        item.mkdir()

    mocker.patch.object(transaction_manager, "_write_journal", side_effect=replace_after_write)
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.PATH_OUTSIDE_VAULT
    redirected_item = vault / "_items" / "ABCD2345"
    assert not (redirected_item / ".staging-r1").exists()


def test_begin_maps_item_swap_during_journal_replace_to_path_escape(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
    mocker,
) -> None:
    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    def swap_parent_before_replace(_self, name: str, payload: bytes, *, replace: bool) -> None:
        del name, payload, replace
        item = vault / "_items" / "ABCD2345"
        try:
            item.replace(item.with_name("ABCD2345-displaced"))
        except PermissionError as exc:
            raise OSError(errno.ELOOP, "open parent handle blocked item swap") from exc
        item.mkdir()
        raise FileNotFoundError("temporary moved with replaced parent")

    mocker.patch.object(
        ParentDirectoryHandle,
        "atomic_replace_bytes",
        autospec=True,
        side_effect=swap_parent_before_replace,
    )
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.PATH_OUTSIDE_VAULT
    redirected_item = vault / "_items" / "ABCD2345"
    assert not (redirected_item / ".transaction.json").exists()
    assert not (redirected_item / ".staging-r1").exists()


def test_begin_rejects_item_replaced_after_staging_mkdir(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
    mocker,
) -> None:
    original = transaction_manager._mkdir_staging

    def replace_after_mkdir(path: Path, parent_handle) -> None:
        child = original(path, parent_handle)
        child.close()
        item = path.parent
        try:
            item.replace(item.with_name("ABCD2345-displaced"))
        except PermissionError as exc:
            raise transaction_manager._path_identity_error(ErrorCode.PATH_OUTSIDE_VAULT) from exc
        item.mkdir()

    mocker.patch.object(transaction_manager, "_mkdir_staging", side_effect=replace_after_mkdir)
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.PATH_OUTSIDE_VAULT


def test_begin_maps_parent_fsync_io_failure_and_preserves_empty_item(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
    mocker,
) -> None:
    mocker.patch.object(
        transaction_manager,
        "_fsync_directory",
        side_effect=OSError(errno.EIO, "disk failure"),
    )
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.begin(
            vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
        )
    assert exc_info.value.problem.code == ErrorCode.OUTPUT_ROOT_NOT_WRITABLE
    item = vault / "_items" / "ABCD2345"
    assert item.is_dir()
    assert list(item.iterdir()) == []


def test_mark_staging_validated_updates_current_journal(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity
) -> None:
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    transaction_manager.mark_staging_validated(handle, lock)
    journal = Journal.model_validate_json((handle.item_dir / ".transaction.json").read_bytes())
    assert journal.state is JournalState.STAGING_VALIDATED


@pytest.mark.parametrize("change", ["run_id", "operation", "item_dir", "staging_dir"])
def test_mark_staging_validated_rejects_noncurrent_handle(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity, change: str
) -> None:
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    updates = {
        "run_id": "other",
        "operation": TransactionOperation.METADATA_REFRESH,
        "item_dir": vault / "_items" / "EFGH2345",
        "staging_dir": handle.item_dir / ".staging-other",
    }
    forged = handle.model_copy(update={change: updates[change]})
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.mark_staging_validated(forged, lock)
    assert exc_info.value.problem.code in {
        ErrorCode.LOCK_OWNERSHIP_MISMATCH,
        ErrorCode.TRANSACTION_STATE_MISMATCH,
    }
    journal = Journal.model_validate_json((handle.item_dir / ".transaction.json").read_bytes())
    assert journal.state is JournalState.STAGING_CREATED


def test_mark_staging_validated_rechecks_disk_lock(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity
) -> None:
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    lock.lock_path.unlink()
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.mark_staging_validated(handle, lock)
    assert exc_info.value.problem.code == ErrorCode.LOCK_OWNERSHIP_MISMATCH


def test_mark_rejects_item_replaced_after_journal_read_without_redirected_write(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
    mocker,
) -> None:
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    original = transaction_manager._read_journal

    def replace_after_read(path: Path, parent_handle=None) -> Journal:
        journal = original(path, parent_handle)
        item = path.parent
        displaced = item.with_name("ABCD2345-displaced")
        try:
            item.replace(displaced)
        except PermissionError as exc:
            raise transaction_manager._state_error(
                "Open item handle blocked journal-read path swap."
            ) from exc
        item.mkdir()
        shutil.copyfile(displaced / ".transaction.json", item / ".transaction.json")
        (item / ".staging-r1").mkdir()
        return journal

    mocker.patch.object(transaction_manager, "_read_journal", side_effect=replace_after_read)
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.mark_staging_validated(handle, lock)
    assert exc_info.value.problem.code == ErrorCode.TRANSACTION_STATE_MISMATCH
    redirected = Journal.model_validate_json((handle.item_dir / ".transaction.json").read_bytes())
    assert redirected.state is JournalState.STAGING_CREATED


def test_mark_rejects_item_replaced_after_journal_write(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
    mocker,
) -> None:
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    initial = (handle.item_dir / ".transaction.json").read_bytes()
    original = transaction_manager._write_journal

    def replace_after_write(path: Path, journal: Journal, **kwargs) -> None:
        item = path.parent
        try:
            item.replace(item.with_name("ABCD2345-displaced"))
        except PermissionError as exc:
            raise transaction_manager._state_error(
                "Open item handle blocked journal-write path swap."
            ) from exc
        item.mkdir()
        (item / ".transaction.json").write_bytes(initial)
        (item / ".staging-r1").mkdir()
        original(path, journal, **kwargs)

    mocker.patch.object(transaction_manager, "_write_journal", side_effect=replace_after_write)
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.mark_staging_validated(handle, lock)
    assert exc_info.value.problem.code == ErrorCode.TRANSACTION_STATE_MISMATCH
    redirected = Journal.model_validate_json((handle.item_dir / ".transaction.json").read_bytes())
    assert redirected.state is JournalState.STAGING_CREATED


def test_mark_staging_validated_rejects_already_validated(
    transaction_manager: TransactionManager, vault: Path, lock: LockIdentity
) -> None:
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    transaction_manager.mark_staging_validated(handle, lock)
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.mark_staging_validated(handle, lock)
    assert exc_info.value.problem.code == ErrorCode.TRANSACTION_STATE_MISMATCH


def test_mark_rejects_internally_consistent_handle_through_item_alias(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
) -> None:
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    alias_item = handle.item_dir.with_name("EFGH2345")
    try:
        alias_item.symlink_to(handle.item_dir, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    forged = handle.model_copy(
        update={
            "item_dir": alias_item,
            "staging_dir": alias_item / ".staging-r1",
        }
    )
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.mark_staging_validated(forged, lock)
    assert exc_info.value.problem.code == ErrorCode.TRANSACTION_STATE_MISMATCH
    journal = Journal.model_validate_json((handle.item_dir / ".transaction.json").read_bytes())
    assert journal.state is JournalState.STAGING_CREATED


def test_mark_rejects_mocked_windows_reparse_item_component(
    transaction_manager: TransactionManager,
    vault: Path,
    lock: LockIdentity,
    mocker,
) -> None:
    handle = transaction_manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    real_lstat = Path.lstat

    def flagged(path: Path):
        result = real_lstat(path)
        if path == handle.item_dir:
            return mocker.Mock(st_mode=result.st_mode, st_file_attributes=0x400)
        return result

    mocker.patch.object(Path, "lstat", autospec=True, side_effect=flagged)
    with pytest.raises(PipelineError) as exc_info:
        transaction_manager.mark_staging_validated(handle, lock)
    assert exc_info.value.problem.code == ErrorCode.TRANSACTION_STATE_MISMATCH
    journal = Journal.model_validate_json((handle.item_dir / ".transaction.json").read_bytes())
    assert journal.state is JournalState.STAGING_CREATED


def test_write_journal_uses_same_directory_tmp_flush_fsync_and_replace(
    transaction_manager: TransactionManager, tmp_path: Path, mocker
) -> None:
    path = tmp_path / ".transaction.json"
    journal = Journal(
        run_id="r1",
        operation=TransactionOperation.FULL_CONVERSION,
        state=JournalState.STAGING_CREATED,
        staging_dir=".staging-r1",
        had_previous_generated=False,
    )
    fsync = mocker.patch("literature_pipeline.vault.transaction.os.fsync", wraps=os.fsync)
    replace = mocker.patch("literature_pipeline.vault.transaction.os.replace", wraps=os.replace)
    transaction_manager._write_journal(path, journal)
    assert fsync.called
    source, destination = replace.call_args.args
    assert Path(source).parent == path.parent
    assert destination == path


def test_fsync_directory_suppresses_only_unsupported_errno(
    transaction_manager: TransactionManager,
    tmp_path: Path,
    mocker,
) -> None:
    mocker.patch("literature_pipeline.vault.transaction.os.name", "posix")
    mocker.patch(
        "literature_pipeline.vault.transaction.os.open",
        side_effect=OSError(errno.ENOTSUP, "unsupported"),
    )
    transaction_manager._fsync_directory(tmp_path)


def test_fsync_directory_propagates_real_io_failure(
    transaction_manager: TransactionManager,
    tmp_path: Path,
    mocker,
) -> None:
    mocker.patch("literature_pipeline.vault.transaction.os.name", "posix")
    mocker.patch("literature_pipeline.vault.transaction.os.open", return_value=123)
    mocker.patch(
        "literature_pipeline.vault.transaction.os.fsync",
        side_effect=OSError(errno.EIO, "disk failure"),
    )
    with pytest.raises(OSError) as exc_info:
        transaction_manager._fsync_directory(tmp_path)
    assert exc_info.value.errno == errno.EIO
