import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from literature_pipeline.conversion.temp_workdir import TempWorkdirOwner
from literature_pipeline.diagnostics.cleaner import Cleaner
from literature_pipeline.domain.contracts import (
    JournalState,
    LockIdentity,
    RecoveryAction,
    RecoveryInspection,
    RecoveryResult,
    TempWorkdirKind,
    TransactionOperation,
)
from literature_pipeline.locking.process_identity import ProcessIdentity
from literature_pipeline.protocol.events import CleanTempRunCompleted
from literature_pipeline.protocol.session import (
    RunContext,
    TaskProtocolSession,
)
from literature_pipeline.protocol.writer import JsonlWriter
from literature_pipeline.vault.transaction import Journal

NOW = datetime(2026, 7, 16, tzinfo=UTC)


def _owner(
    root: Path,
    *,
    kind: TempWorkdirKind,
    pid: int = 9001,
    started: datetime = NOW - timedelta(days=2),
    created: datetime = NOW - timedelta(days=1),
) -> Path:
    run = root / "literature-pipeline" / f"run-{kind.value}-{pid}"
    run.mkdir(parents=True)
    owner = TempWorkdirOwner(
        schema_version=1,
        run_id=run.name,
        pid=pid,
        process_started_at=started,
        created_at=created,
        kind=kind,
    )
    (run / ".owner.json").write_text(owner.model_dump_json(), encoding="utf-8")
    return run


def _stale(_pid: int) -> ProcessIdentity:
    return ProcessIdentity(pid=_pid, started_at=NOW - timedelta(days=3))


def _lock(vault: Path, run_id: str = "clean-run") -> LockIdentity:
    return LockIdentity(
        vault=vault,
        lock_path=vault / "lock",
        run_id=run_id,
        pid=1,
        process_started_at=NOW,
    )


def test_deletes_old_stale_marker_and_diagnostic_owners(tmp_path: Path) -> None:
    marker = _owner(tmp_path, kind=TempWorkdirKind.MARKER_WORKDIR, pid=1)
    (marker / "ABCD2345" / "marker").mkdir(parents=True)
    diagnostic = _owner(tmp_path, kind=TempWorkdirKind.DIAGNOSTIC_WORKDIR, pid=2)
    cleaner = Cleaner(now=lambda: NOW, process_identity=_stale, minimum_age=timedelta(hours=1))

    summary, details = cleaner.clean_temp_roots(tmp_path)

    assert summary.deleted_count == 2
    assert set(details.deleted) == {str(marker), str(diagnostic)}
    assert not marker.exists()
    assert not diagnostic.exists()


def test_active_owner_is_never_deleted(tmp_path: Path) -> None:
    started = NOW - timedelta(days=2)
    active = _owner(tmp_path, kind=TempWorkdirKind.MARKER_WORKDIR, started=started)
    cleaner = Cleaner(
        now=lambda: NOW,
        process_identity=lambda pid: ProcessIdentity(pid=pid, started_at=started),
        minimum_age=timedelta(hours=1),
    )

    summary, details = cleaner.clean_temp_roots(tmp_path)

    assert summary.skipped_active_count == 1
    assert details.skipped_active == [str(active)]
    assert active.exists()


def test_invalid_unknown_and_too_young_owners_are_uncertain(tmp_path: Path) -> None:
    invalid = tmp_path / "literature-pipeline" / "invalid"
    invalid.mkdir(parents=True)
    (invalid / ".owner.json").write_text("{}", encoding="utf-8")
    unknown = tmp_path / "literature-pipeline" / "unknown"
    unknown.mkdir()
    young = _owner(
        tmp_path,
        kind=TempWorkdirKind.DIAGNOSTIC_WORKDIR,
        pid=3,
        created=NOW - timedelta(minutes=1),
    )
    cleaner = Cleaner(now=lambda: NOW, process_identity=_stale, minimum_age=timedelta(hours=1))

    summary, details = cleaner.clean_temp_roots(tmp_path)

    assert summary.skipped_uncertain_count == 3
    assert set(details.skipped_uncertain) == {str(invalid), str(unknown), str(young)}
    assert all(path.exists() for path in (invalid, unknown, young))


def test_owner_change_between_reads_prevents_deletion(tmp_path: Path) -> None:
    run = _owner(tmp_path, kind=TempWorkdirKind.DIAGNOSTIC_WORKDIR)

    def mutate(path: Path) -> None:
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["created_at"] = datetime.now(UTC).isoformat()
        path.write_text(json.dumps(payload), encoding="utf-8")

    cleaner = Cleaner(
        now=lambda: NOW,
        process_identity=_stale,
        minimum_age=timedelta(hours=1),
        before_second_owner_read=mutate,
    )

    summary, _details = cleaner.clean_temp_roots(tmp_path)

    assert summary.skipped_uncertain_count == 1
    assert run.exists()


def test_cleaner_rejects_temp_namespace_symlink(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    namespace = tmp_path / "literature-pipeline"
    try:
        os.symlink(outside, namespace, target_is_directory=True)
    except OSError:
        return

    summary, _details = Cleaner(now=lambda: NOW).clean_temp_roots(tmp_path)

    assert summary.skipped_uncertain_count == 1
    assert outside.exists()


def test_completed_transaction_residue_requires_valid_generated_and_exact_journal(
    tmp_path: Path,
) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    item.mkdir(parents=True)
    generated = item / "generated"
    generated.mkdir()
    staging = item / ".staging-run-1"
    backup = item / ".backup-run-1"
    staging.mkdir()
    backup.mkdir()
    journal = Journal(
        run_id="run-1",
        operation=TransactionOperation.FULL_CONVERSION,
        state=JournalState.COMPLETED,
        staging_dir=staging.name,
        backup_dir=backup.name,
        had_previous_generated=True,
        started_at=NOW,
        updated_at=NOW,
    )
    (item / ".transaction.json").write_text(journal.model_dump_json(), encoding="utf-8")
    transactions = Mock()
    inspection = RecoveryInspection(
        item_dir=item,
        journal_state=JournalState.COMPLETED,
        requires_source_check=False,
        has_unique_backup=True,
        safe_action=RecoveryAction.VALIDATE_COMPLETED,
        generated_exists=True,
        generated_valid=True,
        staging_exists=True,
        backup_exists=True,
    )
    transactions.inspect_recovery.return_value = inspection

    def apply(*_args: object) -> RecoveryResult:
        staging.rmdir()
        backup.rmdir()
        return RecoveryResult(action=RecoveryAction.VALIDATE_COMPLETED)

    transactions.apply_recovery.side_effect = apply
    cleaner = Cleaner(
        now=lambda: NOW,
        generated_valid=lambda path: path == generated,
        transactions=transactions,
    )

    summary, _details = cleaner.clean_transaction_residues(tmp_path, _lock(tmp_path))

    assert summary.deleted_count == 2
    assert generated.is_dir()
    assert not staging.exists()
    assert not backup.exists()


def test_rollback_failed_and_invalid_generated_preserve_all_evidence(tmp_path: Path) -> None:
    for index in range(1, 3):
        item = tmp_path / "_items" / f"ABCD234{index}"
        item.mkdir(parents=True)
        (item / "generated").mkdir()
        (item / f".staging-run-{index}").mkdir()
        if index == 1:
            payload = Journal(
                run_id=f"run-{index}",
                operation=TransactionOperation.FULL_CONVERSION,
                state=JournalState.ROLLBACK_FAILED,
                staging_dir=f".staging-run-{index}",
                backup_dir=None,
                had_previous_generated=False,
                started_at=NOW,
                updated_at=NOW,
            ).model_dump_json()
        else:
            payload = '{"schema_version":1,"run_id":"obsolete"}'
        (item / ".transaction.json").write_text(payload, encoding="utf-8")
        (item / "notes.md").write_bytes(b"notes")
        (item / "derived").mkdir()
    transactions = Mock()
    transactions.inspect_recovery.return_value = RecoveryInspection(
        item_dir=tmp_path / "_items" / "ABCD2341",
        journal_state=JournalState.ROLLBACK_FAILED,
        requires_source_check=False,
        has_unique_backup=False,
        safe_action=RecoveryAction.MANUAL_RECOVERY,
        generated_exists=True,
        generated_valid=False,
        staging_exists=True,
        backup_exists=False,
    )
    cleaner = Cleaner(
        now=lambda: NOW,
        generated_valid=lambda _path: False,
        transactions=transactions,
    )

    summary, _details = cleaner.clean_transaction_residues(tmp_path, _lock(tmp_path))

    assert summary.deleted_count == 0
    assert summary.skipped_uncertain_count == 2
    assert list(tmp_path.rglob("notes.md"))
    assert list(tmp_path.rglob("derived"))


def test_clean_temp_result_uses_distinct_protocol_terminal(tmp_path: Path) -> None:
    run = _owner(tmp_path, kind=TempWorkdirKind.DIAGNOSTIC_WORKDIR)
    summary, details = Cleaner(
        now=lambda: NOW, process_identity=_stale, minimum_age=timedelta(hours=1)
    ).clean_temp_roots(tmp_path)
    rows: list[str] = []

    class Stream:
        def write(self, value: str) -> int:
            rows.append(value)
            return len(value)

        def flush(self) -> None:
            return None

    session = TaskProtocolSession(
        JsonlWriter(Stream(), "clean-run"),  # type: ignore[arg-type]
        RunContext(run_id="clean-run", started_at=NOW),
    )
    session.start()
    session.complete_clean_temp(summary, details)

    terminal = CleanTempRunCompleted.model_validate_json(rows[-1])
    assert terminal.result_kind == "clean_temp_summary"
    assert terminal.details.deleted == [str(run)]


def test_clean_acquires_and_releases_vault_write_lock(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    lock = Mock()
    identity = LockIdentity(
        vault=vault,
        lock_path=tmp_path / "lock",
        run_id="clean-run",
        pid=1,
        process_started_at=NOW,
    )
    lock.acquire.return_value = identity
    cleaner = Cleaner(write_lock=lock, now=lambda: NOW)

    summary, _details = cleaner.clean(vault, run_id="clean-run", temp_root=tmp_path)

    assert summary.deleted_count == 0
    lock.acquire.assert_called_once_with(vault, "clean-run", "clean-temp")
    lock.release.assert_called_once_with(identity)
