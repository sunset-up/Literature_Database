from __future__ import annotations

import errno
import json
import multiprocessing
import os
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from literature_pipeline.domain.contracts import (
    LockProcessState,
    StaleLockStatus,
)
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
)
from literature_pipeline.locking.process_identity import ProcessIdentity
from literature_pipeline.locking.write_lock import SimpleWriteLock


def _posix_release_paused_in_quarantine(
    state: str,
    vault: str,
    quarantined,
    resume,
    outcome,
) -> None:
    import literature_pipeline.vault._directory_handle as directory_handle

    locks = SimpleWriteLock(Path(state))
    identity = locks.acquire(Path(vault), "owner", "convert")
    original_unlink = directory_handle.os.unlink

    def pause_unlink(path, *args, **kwargs):
        if str(path).endswith(".delete"):
            quarantined.set()
            if not resume.wait(timeout=10):
                raise TimeoutError("release was not resumed")
        return original_unlink(path, *args, **kwargs)

    directory_handle.os.unlink = pause_unlink
    try:
        locks.release(identity)
        outcome.put("released")
    except BaseException as exc:
        outcome.put(f"error:{type(exc).__name__}:{exc}")


def _posix_acquire_and_hold(
    state: str,
    vault: str,
    acquired,
    finish,
    outcome,
) -> None:
    locks = SimpleWriteLock(Path(state))
    try:
        identity = locks.acquire(Path(vault), "contender", "convert")
        acquired.set()
        if not finish.wait(timeout=10):
            raise TimeoutError("contender was not released")
        locks.release(identity)
        outcome.put("acquired")
    except BaseException as exc:
        outcome.put(f"error:{type(exc).__name__}:{exc}")


def _posix_hold_guard_until_killed(state: str, vault: str, ready) -> None:
    locks = SimpleWriteLock(Path(state))
    lock_path = locks.lock_path(Path(vault))
    with locks._operation_guard(locks._guard_path(lock_path)):
        ready.set()
        threading.Event().wait(60)


def _posix_acquire_release_once(state: str, vault: str, outcome) -> None:
    locks = SimpleWriteLock(Path(state))
    try:
        identity = locks.acquire(Path(vault), "after-crash", "convert")
        locks.release(identity)
        outcome.put("acquired")
    except BaseException as exc:
        outcome.put(f"error:{type(exc).__name__}:{exc}")


def test_second_writer_cannot_acquire_same_vault(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "run-1", "convert")
    with pytest.raises(PipelineError) as exc_info:
        locks.acquire(vault, "run-2", "convert")
    assert exc_info.value.problem.code is ErrorCode.WRITE_TASK_ALREADY_RUNNING
    assert locks.release(identity).released is True


def test_different_vaults_and_real_path_aliases_are_keyed_correctly(tmp_path: Path) -> None:
    state = tmp_path / "state"
    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    locks = SimpleWriteLock(state)
    a = locks.acquire(first, "a", "convert")
    b = locks.acquire(second, "b", "convert")
    assert a.lock_path != b.lock_path
    with pytest.raises(PipelineError) as exc_info:
        locks.acquire(first / ".", "alias", "convert")
    assert exc_info.value.problem.code is ErrorCode.WRITE_TASK_ALREADY_RUNNING
    assert locks.release(a).released
    assert locks.release(b).released


def test_release_requires_metadata_and_file_identity_owner(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "owner", "convert")
    for field, value in (("run_id", "other"), ("pid", identity.pid + 1)):
        metadata = json.loads(identity.lock_path.read_text(encoding="utf-8"))
        metadata[field] = value
        identity.lock_path.write_text(json.dumps(metadata), encoding="utf-8")
        with pytest.raises(PipelineError) as exc_info:
            locks.release(identity)
        assert exc_info.value.problem.code is ErrorCode.LOCK_OWNERSHIP_MISMATCH
        assert identity.lock_path.exists()
        identity.lock_path.unlink()
        identity = locks.acquire(vault, "owner", "convert")

    replaced = identity.lock_path.with_suffix(".replacement")
    replaced.write_bytes(identity.lock_path.read_bytes())
    os.replace(replaced, identity.lock_path)
    with pytest.raises(PipelineError) as exc_info:
        locks.release(identity)
    assert exc_info.value.problem.code is ErrorCode.LOCK_OWNERSHIP_MISMATCH
    assert identity.lock_path.exists()


def test_release_missing_lock_is_structured_warning(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "run", "convert")
    identity.lock_path.unlink()
    result = locks.release(identity)
    assert result.released is True
    assert result.warning is not None
    assert result.warning.code is WarningCode.LOCK_ALREADY_MISSING


@pytest.mark.skipif(os.name != "nt", reason="exercises native Windows error translation")
def test_inspect_fresh_state_without_lock_directory_reports_missing(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "fresh-state")

    inspection = locks.inspect(vault)

    assert locks._lock_dir.exists() is False
    assert inspection.exists is False
    assert inspection.valid_metadata is False
    assert inspection.process_state is LockProcessState.MISSING


def test_release_preserves_corrupt_lock_and_maps_unlink_failure(tmp_path: Path, mocker) -> None:
    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "run", "convert")
    identity.lock_path.write_text("{", encoding="utf-8")
    with pytest.raises(PipelineError) as exc_info:
        locks.release(identity)
    assert exc_info.value.problem.code is ErrorCode.LOCK_METADATA_INVALID
    assert identity.lock_path.exists()

    identity.lock_path.unlink()
    identity = locks.acquire(vault, "run", "convert")
    mocker.patch.object(
        ParentDirectoryHandle,
        "remove_file_if_identity",
        autospec=True,
        side_effect=PermissionError("denied"),
    )
    with pytest.raises(PipelineError) as exc_info:
        locks.release(identity)
    assert exc_info.value.problem.code is ErrorCode.LOCK_CLEAR_FAILED


def test_inspect_detects_pid_reuse_and_uncertain_identity(tmp_path: Path, mocker) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "run", "convert")
    mocker.patch(
        "literature_pipeline.locking.write_lock.current_process_identity",
        return_value=ProcessIdentity(
            pid=identity.pid,
            started_at=identity.process_started_at + timedelta(seconds=1),
        ),
    )
    assert locks.inspect(vault).process_state is LockProcessState.STALE
    mocker.patch(
        "literature_pipeline.locking.write_lock.current_process_identity",
        side_effect=PipelineError(
            ErrorProblem(
                code=ErrorCode.PROCESS_IDENTITY_UNAVAILABLE,
                message="unknown",
                suggestion="inspect",
                retryable=False,
            )
        ),
    )
    assert locks.inspect(vault).process_state is LockProcessState.UNCERTAIN


def test_clear_stale_double_reads_and_never_deletes_changed_lock(tmp_path: Path, mocker) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "run", "convert")
    stale = ProcessIdentity(
        pid=identity.pid,
        started_at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    mocker.patch(
        "literature_pipeline.locking.write_lock.current_process_identity",
        return_value=stale,
    )
    original = locks._read_snapshot
    calls = 0

    def changed(path: Path):
        nonlocal calls
        result = original(path)
        calls += 1
        if calls == 1:
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["run_id"] = "new-run"
            path.write_text(json.dumps(payload), encoding="utf-8")
        return result

    mocker.patch.object(locks, "_read_snapshot", side_effect=changed)
    result = locks.clear_stale(vault)
    assert result.status is StaleLockStatus.UNCERTAIN
    assert result.code is ErrorCode.LOCK_CHANGED_DURING_CLEANUP
    assert identity.lock_path.exists()


def test_clear_stale_clears_only_verified_stale_lock(tmp_path: Path, mocker) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "run", "convert")
    mocker.patch(
        "literature_pipeline.locking.write_lock.current_process_identity",
        return_value=ProcessIdentity(
            pid=identity.pid,
            started_at=identity.process_started_at + timedelta(seconds=2),
        ),
    )
    result = locks.clear_stale(vault)
    assert result.status is StaleLockStatus.STALE_LOCK_CLEARED
    assert not identity.lock_path.exists()


def test_clear_stale_reports_delete_permission_failure(tmp_path: Path, mocker) -> None:
    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "run", "convert")
    mocker.patch(
        "literature_pipeline.locking.write_lock.current_process_identity",
        return_value=ProcessIdentity(
            pid=identity.pid,
            started_at=identity.process_started_at + timedelta(seconds=2),
        ),
    )
    mocker.patch.object(
        ParentDirectoryHandle,
        "remove_file_if_identity",
        autospec=True,
        side_effect=PermissionError("denied"),
    )
    result = locks.clear_stale(vault)
    assert result.status is StaleLockStatus.UNCERTAIN
    assert result.code is ErrorCode.LOCK_CLEAR_FAILED
    assert identity.lock_path.exists()


def test_lock_metadata_preserves_utc_microseconds(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    identity = SimpleWriteLock(tmp_path / "state").acquire(vault, "run", "convert")
    metadata = json.loads(identity.lock_path.read_text(encoding="utf-8"))
    assert metadata["process_started_at"].endswith("Z")
    assert "." in metadata["process_started_at"]


def test_release_swap_at_identity_conditioned_delete_preserves_replacement(
    tmp_path: Path, mocker
) -> None:
    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "owner", "convert")

    def swap_then_reject(name: str, _expected) -> None:
        assert name == identity.lock_path.name
        identity.lock_path.replace(identity.lock_path.with_suffix(".old"))
        replacement = json.loads(
            identity.lock_path.with_suffix(".old").read_text(encoding="utf-8")
        )
        replacement["run_id"] = "replacement"
        identity.lock_path.write_text(json.dumps(replacement), encoding="utf-8")
        raise OSError("identity changed")

    mocker.patch.object(
        ParentDirectoryHandle,
        "remove_file_if_identity",
        create=True,
        side_effect=swap_then_reject,
    )
    with pytest.raises(PipelineError) as exc_info:
        locks.release(identity)
    assert exc_info.value.problem.code is ErrorCode.LOCK_OWNERSHIP_MISMATCH
    assert json.loads(identity.lock_path.read_text(encoding="utf-8"))["run_id"] == "replacement"


def test_clear_stale_swap_at_identity_conditioned_delete_preserves_replacement(
    tmp_path: Path, mocker
) -> None:
    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    identity = locks.acquire(vault, "stale", "convert")
    mocker.patch(
        "literature_pipeline.locking.write_lock.current_process_identity",
        return_value=ProcessIdentity(
            pid=identity.pid,
            started_at=identity.process_started_at + timedelta(seconds=2),
        ),
    )

    def swap_then_reject(name: str, _expected) -> None:
        assert name == identity.lock_path.name
        identity.lock_path.replace(identity.lock_path.with_suffix(".old"))
        replacement = json.loads(
            identity.lock_path.with_suffix(".old").read_text(encoding="utf-8")
        )
        replacement["run_id"] = "replacement"
        identity.lock_path.write_text(json.dumps(replacement), encoding="utf-8")
        raise OSError("identity changed")

    mocker.patch.object(
        ParentDirectoryHandle,
        "remove_file_if_identity",
        create=True,
        side_effect=swap_then_reject,
    )
    result = locks.clear_stale(vault)
    assert result.status is StaleLockStatus.UNCERTAIN
    assert result.code is ErrorCode.LOCK_CHANGED_DURING_CLEANUP
    assert json.loads(identity.lock_path.read_text(encoding="utf-8"))["run_id"] == "replacement"


def test_lock_snapshot_uses_one_anchored_handle_not_path_reopens(tmp_path: Path, mocker) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    locks.acquire(vault, "run", "convert")
    mocker.patch.object(Path, "read_bytes", autospec=True, side_effect=AssertionError("path read"))
    mocker.patch.object(Path, "lstat", autospec=True, side_effect=AssertionError("path stat"))
    inspection = locks.inspect(vault)
    assert inspection.valid_metadata is True
    assert inspection.run_id == "run"


def test_native_identity_conditioned_delete_never_deletes_same_name_replacement(
    tmp_path: Path,
) -> None:
    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    parent = tmp_path / "locks"
    parent.mkdir()
    path = parent / "vault.lock"
    path.write_bytes(b"old")
    with ParentDirectoryHandle.open(parent) as handle:
        expected = handle.child_identity(path.name)
        path.replace(parent / "old-displaced.lock")
        path.write_bytes(b"replacement")
        with pytest.raises(OSError):
            handle.remove_file_if_identity(path.name, expected)
    assert path.read_bytes() == b"replacement"


def test_every_lock_operation_enters_per_lock_guard(tmp_path: Path, mocker) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    locks = SimpleWriteLock(tmp_path / "state")
    entered: list[Path] = []

    @contextmanager
    def guard(path: Path):
        entered.append(path)
        yield

    mocker.patch.object(locks, "_operation_guard", create=True, side_effect=guard)
    identity = locks.acquire(vault, "run-1", "convert")
    locks.release(identity)
    stale = locks.acquire(vault, "run-2", "convert")
    mocker.patch(
        "literature_pipeline.locking.write_lock.current_process_identity",
        return_value=ProcessIdentity(
            pid=stale.pid,
            started_at=stale.process_started_at + timedelta(seconds=2),
        ),
    )
    locks.clear_stale(vault)
    assert len(entered) == 4
    assert len({path.name for path in entered}) == 1
    assert entered[0].suffix == ".guard"


@pytest.mark.parametrize("flag", ["O_NOFOLLOW", "O_CREAT", "O_RDWR"])
def test_posix_guard_fails_closed_when_required_capability_is_missing(
    tmp_path: Path, mocker, flag: str
) -> None:
    from literature_pipeline.locking.write_lock import _required_posix_guard_flag

    mocker.patch(
        "literature_pipeline.locking.write_lock.os.O_NOFOLLOW",
        0 if flag == "O_NOFOLLOW" else getattr(os, "O_NOFOLLOW", 1),
        create=True,
    )
    if flag != "O_NOFOLLOW":
        mocker.patch(
            f"literature_pipeline.locking.write_lock.os.{flag}",
            0,
            create=True,
        )
    with pytest.raises(OSError) as exc_info:
        _required_posix_guard_flag(flag)
    assert exc_info.value.errno == errno.ENOTSUP


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX flock and rename semantics")
def test_posix_guard_blocks_acquire_while_lock_is_quarantined(tmp_path: Path, mocker) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    state = tmp_path / "state"
    owner = SimpleWriteLock(state)
    contender = SimpleWriteLock(state)
    identity = owner.acquire(vault, "owner", "convert")
    quarantined = threading.Event()
    resume = threading.Event()
    acquired = threading.Event()
    original_unlink = os.unlink

    def pause_quarantine_unlink(path, *args, **kwargs):
        if str(path).endswith(".delete"):
            quarantined.set()
            assert resume.wait(timeout=5)
        return original_unlink(path, *args, **kwargs)

    mocker.patch("literature_pipeline.vault._directory_handle.os.unlink", pause_quarantine_unlink)
    release_thread = threading.Thread(target=owner.release, args=(identity,))

    def acquire_contender() -> None:
        contender.acquire(vault, "contender", "convert")
        acquired.set()

    release_thread.start()
    assert quarantined.wait(timeout=5)
    acquire_thread = threading.Thread(target=acquire_contender)
    acquire_thread.start()
    assert not acquired.wait(timeout=0.2)
    resume.set()
    release_thread.join(timeout=5)
    acquire_thread.join(timeout=5)
    assert acquired.is_set()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX spawn and flock semantics")
def test_posix_spawned_process_blocks_during_quarantine_then_acquires(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    vault = tmp_path / "vault"
    vault.mkdir()
    state = tmp_path / "state"
    quarantined = ctx.Event()
    resume = ctx.Event()
    acquired = ctx.Event()
    finish = ctx.Event()
    outcome = ctx.Queue()
    owner = ctx.Process(
        target=_posix_release_paused_in_quarantine,
        args=(str(state), str(vault), quarantined, resume, outcome),
    )
    contender = ctx.Process(
        target=_posix_acquire_and_hold,
        args=(str(state), str(vault), acquired, finish, outcome),
    )
    owner.start()
    assert quarantined.wait(timeout=10)
    contender.start()
    assert not acquired.wait(timeout=0.3)
    resume.set()
    assert acquired.wait(timeout=10)
    inspection = SimpleWriteLock(state).inspect(vault)
    assert inspection.run_id == "contender"
    assert inspection.process_state is LockProcessState.RUNNING
    finish.set()
    owner.join(timeout=10)
    contender.join(timeout=10)
    assert owner.exitcode == 0
    assert contender.exitcode == 0
    assert sorted((outcome.get(timeout=2), outcome.get(timeout=2))) == [
        "acquired",
        "released",
    ]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX spawn and flock semantics")
def test_posix_flock_is_released_after_guard_holder_crashes(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    vault = tmp_path / "vault"
    vault.mkdir()
    state = tmp_path / "state"
    ready = ctx.Event()
    holder = ctx.Process(
        target=_posix_hold_guard_until_killed,
        args=(str(state), str(vault), ready),
    )
    holder.start()
    assert ready.wait(timeout=10)
    holder.terminate()
    holder.join(timeout=10)
    assert holder.exitcode is not None
    outcome = ctx.Queue()
    successor = ctx.Process(
        target=_posix_acquire_release_once,
        args=(str(state), str(vault), outcome),
    )
    successor.start()
    successor.join(timeout=10)
    assert successor.exitcode == 0
    assert outcome.get(timeout=2) == "acquired"
    guard = SimpleWriteLock(state)._guard_path(SimpleWriteLock(state).lock_path(vault))
    assert guard.is_file()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX rename semantics")
def test_posix_identity_mismatch_restores_nonregular_replacement(tmp_path: Path) -> None:
    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    parent = tmp_path / "locks"
    parent.mkdir()
    path = parent / "vault.lock"
    path.write_bytes(b"old")
    with ParentDirectoryHandle.open(parent) as handle:
        expected = handle.child_identity(path.name)
        path.replace(parent / "old-displaced.lock")
        path.mkdir()
        with pytest.raises(OSError):
            handle.remove_file_if_identity(path.name, expected)
    assert path.is_dir()
