from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

from literature_pipeline.diagnostics.verifier import (
    RepairDecision,
    VerificationSnapshot,
    Verifier,
)
from literature_pipeline.domain.contracts import (
    LockIdentity,
    RecoveryAction,
    RecoveryInspection,
    RecoveryResult,
    ReleaseResult,
)
from literature_pipeline.domain.errors import ErrorCode


def _snapshot(**changes: object) -> VerificationSnapshot:
    values: dict[str, object] = {
        "manifest_valid": True,
        "article_hash_matches": True,
        "body_hash_matches": True,
        "resources_valid": True,
        "metadata_current": True,
        "manifest_migration_required": False,
        "transaction_certain": True,
        "multiple_backups": False,
    }
    values.update(changes)
    return VerificationSnapshot.model_validate(values)


def _write_lock(item_dir: Path) -> tuple[Mock, LockIdentity]:
    vault = item_dir.parent.parent if item_dir.parent.name == "_items" else item_dir.parent
    identity = LockIdentity(
        vault=vault,
        lock_path=vault / "lock",
        run_id="verify-repair",
        pid=1,
        process_started_at=datetime(2026, 7, 16, tzinfo=UTC),
    )
    service = Mock()
    service.acquire.return_value = identity
    service.release.return_value = ReleaseResult(released=True)
    return service, identity


def test_default_verify_is_read_only(tmp_path: Path) -> None:
    repair = Mock()
    verifier = Verifier(inspector=lambda _path: _snapshot(), repair=repair)

    result = verifier.verify(tmp_path, repair=False)

    assert result.valid is True
    assert result.decision is RepairDecision.REPORT_ONLY
    repair.assert_not_called()


def test_repair_never_adopts_modified_body_when_source_unavailable(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(b"original manifest\n")
    repair = Mock()
    lock, _identity = _write_lock(tmp_path)
    verifier = Verifier(
        inspector=lambda _path: _snapshot(body_hash_matches=False),
        source_available=lambda _path: False,
        repair=repair,
        write_lock=lock,
    )

    result = verifier.verify(tmp_path, repair=True)

    assert result.error is not None
    assert result.error.code is ErrorCode.SOURCE_UNAVAILABLE_FOR_REPAIR
    assert result.decision is RepairDecision.REPORT_ONLY
    assert manifest.read_bytes() == b"original manifest\n"
    repair.assert_not_called()


def test_article_hash_change_with_same_body_uses_metadata_refresh(tmp_path: Path) -> None:
    repair = Mock()
    lock, identity = _write_lock(tmp_path)
    verifier = Verifier(
        inspector=lambda _path: _snapshot(article_hash_matches=False, metadata_current=False),
        source_available=lambda _path: True,
        repair=repair,
        write_lock=lock,
    )

    result = verifier.verify(tmp_path, repair=True)

    assert result.decision is RepairDecision.METADATA_REFRESH
    repair.assert_called_once_with(RepairDecision.METADATA_REFRESH, tmp_path, identity)


def test_missing_asset_uses_full_conversion_when_source_available(tmp_path: Path) -> None:
    repair = Mock()
    lock, identity = _write_lock(tmp_path)
    verifier = Verifier(
        inspector=lambda _path: _snapshot(resources_valid=False),
        source_available=lambda _path: True,
        repair=repair,
        write_lock=lock,
    )

    result = verifier.verify(tmp_path, repair=True)

    assert result.decision is RepairDecision.FULL_CONVERSION
    repair.assert_called_once_with(RepairDecision.FULL_CONVERSION, tmp_path, identity)


def test_safe_manifest_migration_precedes_other_repairs(tmp_path: Path) -> None:
    repair = Mock()
    lock, identity = _write_lock(tmp_path)
    verifier = Verifier(
        inspector=lambda _path: _snapshot(manifest_migration_required=True),
        repair=repair,
        write_lock=lock,
    )

    result = verifier.verify(tmp_path, repair=True)

    assert result.decision is RepairDecision.MIGRATE_MANIFEST
    repair.assert_called_once_with(RepairDecision.MIGRATE_MANIFEST, tmp_path, identity)


def test_verify_with_existing_lock_never_acquires_or_releases(mocker, tmp_path: Path) -> None:
    identity = mocker.sentinel.identity
    write_lock = mocker.Mock()
    repair = mocker.Mock()
    verifier = Verifier(
        inspector=lambda _path: _snapshot(article_hash_matches=False),
        source_available=lambda _path: True,
        repair=repair,
        write_lock=write_lock,
    )

    result = verifier.verify_with_lock(tmp_path, identity)

    assert result.decision is RepairDecision.METADATA_REFRESH
    repair.assert_called_once_with(RepairDecision.METADATA_REFRESH, tmp_path, identity)
    write_lock.acquire.assert_not_called()
    write_lock.release.assert_not_called()


def test_verify_with_existing_lock_executes_deterministic_recovery(
    mocker, tmp_path: Path
) -> None:
    identity = mocker.sentinel.identity
    transactions = mocker.Mock()
    transactions.inspect_recovery.return_value = RecoveryInspection(
        item_dir=tmp_path,
        journal_state=None,
        requires_source_check=False,
        has_unique_backup=True,
        safe_action=RecoveryAction.RESTORE_BACKUP,
    )
    transactions.apply_recovery.return_value = RecoveryResult(
        action=RecoveryAction.RESTORE_BACKUP
    )
    snapshots = iter([_snapshot(recovery_required=True), _snapshot()])
    verifier = Verifier(
        inspector=lambda _path: next(snapshots),
        transactions=transactions,
    )

    result = verifier.verify_with_lock(tmp_path, identity)

    assert result.valid
    transactions.inspect_recovery.assert_called_once_with(tmp_path, identity)
    transactions.apply_recovery.assert_called_once_with(
        transactions.inspect_recovery.return_value, None, identity
    )


def test_invalid_journal_and_multiple_backups_are_report_only(tmp_path: Path) -> None:
    for snapshot in (
        _snapshot(transaction_certain=False),
        _snapshot(multiple_backups=True),
    ):
        repair = Mock()
        lock, _identity = _write_lock(tmp_path)
        verifier = Verifier(
            inspector=lambda _path, value=snapshot: value,
            repair=repair,
            write_lock=lock,
        )

        result = verifier.verify(tmp_path, repair=True)

        assert result.decision is RepairDecision.REPORT_ONLY
        assert result.error is not None
        assert result.error.code is ErrorCode.TRANSACTION_RECOVERY_REQUIRED
        repair.assert_not_called()


def test_repair_does_not_modify_notes_or_derived(tmp_path: Path) -> None:
    notes = tmp_path / "notes.md"
    derived = tmp_path / "derived"
    derived.mkdir()
    derived_file = derived / "manual.txt"
    notes.write_bytes(b"manual notes")
    derived_file.write_bytes(b"manual derived")
    lock, _identity = _write_lock(tmp_path)
    verifier = Verifier(
        inspector=lambda _path: _snapshot(metadata_current=False),
        source_available=lambda _path: True,
        repair=lambda _decision, _path, _lock: None,
        write_lock=lock,
    )

    verifier.verify(tmp_path, repair=True)

    assert notes.read_bytes() == b"manual notes"
    assert derived_file.read_bytes() == b"manual derived"


def test_metadata_refresh_refuses_repair_without_source(tmp_path: Path) -> None:
    repair = Mock()
    lock, _identity = _write_lock(tmp_path)
    verifier = Verifier(
        inspector=lambda _path: _snapshot(metadata_current=False),
        source_available=lambda _path: False,
        repair=repair,
        write_lock=lock,
    )

    result = verifier.verify(tmp_path, repair=True)

    assert result.error is not None
    assert result.error.code is ErrorCode.SOURCE_UNAVAILABLE_FOR_REPAIR
    repair.assert_not_called()


def test_repair_acquires_and_releases_write_lock(tmp_path: Path) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    item.mkdir(parents=True)
    lock = Mock()
    identity = LockIdentity(
        vault=tmp_path,
        lock_path=tmp_path / "lock",
        run_id="repair-run",
        pid=1,
        process_started_at=datetime(2026, 7, 16, tzinfo=UTC),
    )
    lock.acquire.return_value = identity
    lock.release.return_value = ReleaseResult(released=True)
    verifier = Verifier(
        inspector=lambda _path: _snapshot(metadata_current=False),
        source_available=lambda _path: True,
        repair=lambda _decision, _path, _lock: None,
        write_lock=lock,
        run_id=lambda: "repair-run",
    )

    verifier.verify(item, repair=True)

    lock.acquire.assert_called_once_with(tmp_path, "repair-run", "verify --repair")
    lock.release.assert_called_once_with(identity)
