import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from literature_pipeline.conversion.temp_workdir import TempWorkdirOwner
from literature_pipeline.diagnostics.cleaner import Cleaner
from literature_pipeline.diagnostics.verifier import RepairDecision, VerificationSnapshot, Verifier
from literature_pipeline.domain.contracts import (
    JournalState,
    LockIdentity,
    RecoveryAction,
    RecoveryInspection,
    RecoveryResult,
    ReleaseResult,
    TempWorkdirKind,
    TransactionOperation,
    ValidationResult,
)
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.locking.process_identity import (
    ProcessIdentity,
    current_process_identity,
)
from literature_pipeline.vault.transaction import Journal, TransactionManager

NOW = datetime(2026, 7, 16, tzinfo=UTC)


def _owner(root: Path, run_id: str = "race-run") -> Path:
    run = root / "literature-pipeline" / run_id
    run.mkdir(parents=True)
    owner = TempWorkdirOwner(
        schema_version=1,
        run_id=run_id,
        pid=999_999_999,
        process_started_at=NOW - timedelta(days=2),
        created_at=NOW - timedelta(days=1),
        kind=TempWorkdirKind.DIAGNOSTIC_WORKDIR,
    )
    (run / ".owner.json").write_text(owner.model_dump_json(), encoding="utf-8")
    return run


def test_owner_replacement_during_stale_lookup_is_uncertain(tmp_path: Path) -> None:
    run = _owner(tmp_path)

    def replace_then_stale(pid: int):
        payload = json.loads((run / ".owner.json").read_text(encoding="utf-8"))
        payload["created_at"] = NOW.isoformat()
        (run / ".owner.json").write_text(json.dumps(payload), encoding="utf-8")
        return current_process_identity(pid)

    summary, _details = Cleaner(
        now=lambda: NOW,
        process_identity=replace_then_stale,
        minimum_age=timedelta(hours=1),
    ).clean_temp_roots(tmp_path)

    assert summary.deleted_count == 0
    assert summary.skipped_uncertain_count == 1
    assert run.exists()


def test_same_name_directory_replacement_during_stale_lookup_is_uncertain(
    tmp_path: Path,
) -> None:
    run = _owner(tmp_path)
    original_payload = (run / ".owner.json").read_bytes()

    def replace_then_stale(pid: int):
        moved = run.with_name("moved-run")
        run.rename(moved)
        run.mkdir()
        (run / ".owner.json").write_bytes(original_payload)
        return current_process_identity(pid)

    summary, _details = Cleaner(
        now=lambda: NOW,
        process_identity=replace_then_stale,
        minimum_age=timedelta(hours=1),
    ).clean_temp_roots(tmp_path)

    assert summary.deleted_count == 0
    assert summary.skipped_uncertain_count == 1
    assert run.exists()


def test_same_name_directory_replacement_with_same_owner_file_is_uncertain(
    tmp_path: Path,
) -> None:
    run = _owner(tmp_path)

    def replace_with_hardlinked_owner(pid: int) -> ProcessIdentity:
        moved = run.with_name("moved-hardlink-run")
        run.rename(moved)
        run.mkdir()
        (run / ".owner.json").hardlink_to(moved / ".owner.json")
        return ProcessIdentity(pid=pid, started_at=NOW - timedelta(days=3))

    summary, _details = Cleaner(
        now=lambda: NOW,
        process_identity=replace_with_hardlinked_owner,
        minimum_age=timedelta(hours=1),
    ).clean_temp_roots(tmp_path)

    assert summary.deleted_count == 0
    assert summary.skipped_uncertain_count == 1
    assert run.exists()


def test_final_boundary_active_same_name_replacement_is_never_deleted(
    tmp_path: Path,
) -> None:
    run = _owner(tmp_path)

    def replace_at_delete(_path: Path) -> None:
        run.rename(run.with_name("stale-final-boundary"))
        run.mkdir()
        active = TempWorkdirOwner(
            schema_version=1,
            run_id=run.name,
            pid=123,
            process_started_at=NOW,
            created_at=NOW - timedelta(days=1),
            kind=TempWorkdirKind.DIAGNOSTIC_WORKDIR,
        )
        (run / ".owner.json").write_text(active.model_dump_json(), encoding="utf-8")

    summary, _details = Cleaner(
        now=lambda: NOW,
        process_identity=lambda pid: ProcessIdentity(
            pid=pid, started_at=NOW - timedelta(days=3)
        ),
        minimum_age=timedelta(hours=1),
        before_identity_bound_remove=replace_at_delete,
    ).clean_temp_roots(tmp_path)

    assert summary.deleted_count == 0
    assert summary.skipped_uncertain_count == 1
    owner = TempWorkdirOwner.model_validate_json((run / ".owner.json").read_bytes())
    assert owner.pid == 123


def _snapshot() -> VerificationSnapshot:
    return VerificationSnapshot(
        manifest_valid=True,
        article_hash_matches=True,
        body_hash_matches=True,
        resources_valid=True,
        metadata_current=False,
        manifest_migration_required=False,
        transaction_certain=True,
        multiple_backups=False,
    )


def _identity(vault: Path) -> LockIdentity:
    return LockIdentity(
        vault=vault,
        lock_path=vault / "lock",
        run_id="repair-run",
        pid=1,
        process_started_at=NOW,
    )


def test_repair_without_lock_service_is_rejected_before_inspection(tmp_path: Path) -> None:
    inspect = Mock(return_value=_snapshot())
    verifier = Verifier(
        inspector=inspect,
        source_available=lambda _path: True,
        repair=Mock(),
    )

    with pytest.raises(PipelineError) as exc_info:
        verifier.verify(tmp_path, repair=True)

    assert exc_info.value.problem.code is ErrorCode.LOCK_ACQUISITION_FAILED
    inspect.assert_not_called()


def test_read_only_stale_metadata_is_invalid_without_lock_or_mutation(tmp_path: Path) -> None:
    lock_service = Mock()
    repair = Mock()
    verifier = Verifier(
        inspector=lambda _path: _snapshot(),
        repair=repair,
        write_lock=lock_service,
    )

    result = verifier.verify(tmp_path, repair=False)

    assert result.valid is False
    assert result.error is not None
    lock_service.acquire.assert_not_called()
    repair.assert_not_called()


def test_read_only_recovery_required_is_invalid_without_lock_or_mutation(
    tmp_path: Path,
) -> None:
    lock_service = Mock()
    repair = Mock()
    verifier = Verifier(
        inspector=lambda _path: VerificationSnapshot(
            **(_snapshot().model_dump() | {"recovery_required": True})
        ),
        repair=repair,
        write_lock=lock_service,
    )

    result = verifier.verify(tmp_path, repair=False)

    assert result.valid is False
    assert result.error is not None
    lock_service.acquire.assert_not_called()
    repair.assert_not_called()


def test_repair_executor_receives_owned_lock_identity(tmp_path: Path) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    item.mkdir(parents=True)
    lock_service = Mock()
    identity = _identity(tmp_path)
    lock_service.acquire.return_value = identity
    lock_service.release.return_value = ReleaseResult(released=True)
    repair = Mock()
    verifier = Verifier(
        inspector=lambda _path: _snapshot(),
        source_available=lambda _path: True,
        repair=repair,
        write_lock=lock_service,
        run_id=lambda: "repair-run",
    )

    verifier.verify(item, repair=True)

    repair.assert_called_once_with(RepairDecision.METADATA_REFRESH, item, identity)


def test_repair_release_failure_is_surfaced(tmp_path: Path) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    item.mkdir(parents=True)
    lock_service = Mock()
    identity = _identity(tmp_path)
    lock_service.acquire.return_value = identity
    lock_service.release.return_value = ReleaseResult(
        released=False,
        error=ErrorProblem(
            code=ErrorCode.LOCK_OWNERSHIP_MISMATCH,
            message="changed",
            suggestion="inspect",
            retryable=False,
        ),
    )
    verifier = Verifier(
        inspector=lambda _path: _snapshot(),
        source_available=lambda _path: True,
        repair=Mock(),
        write_lock=lock_service,
    )

    with pytest.raises(PipelineError) as exc_info:
        verifier.verify(item, repair=True)

    assert exc_info.value.problem.code is ErrorCode.LOCK_OWNERSHIP_MISMATCH


def test_clean_temp_release_failure_cannot_return_success(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    identity = _identity(vault)
    lock_service = Mock()
    lock_service.acquire.return_value = identity
    lock_service.release.return_value = ReleaseResult(
        released=False,
        error=ErrorProblem(
            code=ErrorCode.LOCK_OWNERSHIP_MISMATCH,
            message="changed",
            suggestion="inspect",
            retryable=False,
        ),
    )
    cleaner = Cleaner(write_lock=lock_service)

    with pytest.raises(PipelineError) as exc_info:
        cleaner.clean(vault, run_id="repair-run", temp_root=tmp_path)

    assert exc_info.value.problem.code is ErrorCode.LOCK_OWNERSHIP_MISMATCH


def test_clean_temp_release_exception_is_surfaced(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    lock_service = Mock()
    lock_service.acquire.return_value = _identity(vault)
    release_error = PipelineError(
        ErrorProblem(
            code=ErrorCode.LOCK_CLEAR_FAILED,
            message="release failed",
            suggestion="inspect",
            retryable=False,
        )
    )
    lock_service.release.side_effect = release_error
    cleaner = Cleaner(write_lock=lock_service)

    with pytest.raises(PipelineError) as exc_info:
        cleaner.clean(vault, run_id="repair-run", temp_root=tmp_path)

    assert exc_info.value is release_error


def _generated(item: Path) -> tuple[Path, bytes, object]:
    generated = item / "generated"
    generated.mkdir(parents=True)
    article = b"---\ntitle: Test\n---\n\nbody\n"
    (generated / "article.md").write_bytes(article)
    (generated / "manifest.json").write_bytes(b"strict manifest\n")
    body = b"body\n"
    outputs = SimpleNamespace(
        article_sha256=hashlib.sha256(article).hexdigest(),
        body_sha256=hashlib.sha256(body).hexdigest(),
    )
    return generated, article, SimpleNamespace(outputs=outputs)


def test_production_inspection_uses_metadata_and_source_comparisons(tmp_path: Path) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    _generated_dir, _article, manifest = _generated(item)
    lock_service = Mock()
    identity = _identity(tmp_path)
    lock_service.acquire.return_value = identity
    lock_service.release.return_value = ReleaseResult(released=True)
    manifests = Mock()
    manifests.load.return_value = manifest
    validator = Mock()
    validator.validate.return_value = ValidationResult(valid=True)
    repair = Mock()
    verifier = Verifier(
        source_available=lambda _path: True,
        repair=repair,
        write_lock=lock_service,
        manifests=manifests,
        generated_validator=validator,
        metadata_current=lambda _path, _manifest: False,
        source_matches=lambda _path, _manifest: True,
    )

    result = verifier.verify(item, repair=True)

    assert result.decision is RepairDecision.METADATA_REFRESH
    repair.assert_called_once_with(RepairDecision.METADATA_REFRESH, item, identity)


def test_production_recovery_uses_transaction_manager_inspect_and_apply(
    tmp_path: Path,
) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    _generated_dir, _article, manifest = _generated(item)
    journal = Journal(
        run_id="old-run",
        operation=TransactionOperation.FULL_CONVERSION,
        state=JournalState.STAGING_CREATED,
        staging_dir=".staging-old-run",
        backup_dir=None,
        had_previous_generated=False,
        started_at=NOW,
        updated_at=NOW,
    )
    (item / ".transaction.json").write_text(journal.model_dump_json(), encoding="utf-8")
    identity = _identity(tmp_path)
    lock_service = Mock()
    lock_service.acquire.return_value = identity
    lock_service.release.return_value = ReleaseResult(released=True)
    inspection = RecoveryInspection(
        item_dir=item,
        journal_state=JournalState.STAGING_CREATED,
        requires_source_check=False,
        has_unique_backup=False,
        safe_action=RecoveryAction.RESTART_CONVERSION,
    )
    recovered = RecoveryInspection(
        item_dir=item,
        journal_state=None,
        requires_source_check=False,
        has_unique_backup=False,
        safe_action=RecoveryAction.NO_ACTION,
    )
    transactions = Mock()
    transactions.inspect_recovery.side_effect = [inspection, inspection, recovered]
    transactions.apply_recovery.return_value = RecoveryResult(
        action=RecoveryAction.RESTART_CONVERSION
    )
    manifests = Mock()
    manifests.load.return_value = manifest
    validator = Mock()
    validator.validate.return_value = ValidationResult(valid=True)
    verifier = Verifier(
        write_lock=lock_service,
        transactions=transactions,
        manifests=manifests,
        generated_validator=validator,
    )

    result = verifier.verify(item, repair=True)

    assert result.valid is True
    assert result.decision is RepairDecision.REPORT_ONLY
    transactions.apply_recovery.assert_called_once_with(inspection, None, identity)


def test_restart_recovery_with_absent_generated_stays_invalid_and_keeps_warning(
    tmp_path: Path,
) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    item.mkdir(parents=True)
    journal = Journal(
        run_id="old-run",
        operation=TransactionOperation.FULL_CONVERSION,
        state=JournalState.STAGING_CREATED,
        staging_dir=".staging-old-run",
        backup_dir=None,
        had_previous_generated=False,
        started_at=NOW,
        updated_at=NOW,
    )
    (item / ".transaction.json").write_text(journal.model_dump_json(), encoding="utf-8")
    identity = _identity(tmp_path)
    lock_service = Mock()
    lock_service.acquire.return_value = identity
    lock_service.release.return_value = ReleaseResult(released=True)
    before = RecoveryInspection(
        item_dir=item,
        journal_state=JournalState.STAGING_CREATED,
        requires_source_check=False,
        has_unique_backup=False,
        safe_action=RecoveryAction.RESTART_CONVERSION,
    )
    after = RecoveryInspection(
        item_dir=item,
        journal_state=None,
        requires_source_check=False,
        has_unique_backup=False,
        safe_action=RecoveryAction.NO_ACTION,
    )
    transactions = Mock()
    transactions.inspect_recovery.side_effect = [before, before, after]
    warning = WarningProblem(
        code=WarningCode.RECOVERED_PREVIOUS_OUTPUT,
        message="Recovered residue.",
        suggestion="Regenerate output.",
    )
    transactions.apply_recovery.return_value = RecoveryResult(
        action=RecoveryAction.RESTART_CONVERSION,
        warnings=(warning,),
    )
    verifier = Verifier(
        write_lock=lock_service,
        transactions=transactions,
        source_available=lambda _path: False,
    )

    result = verifier.verify(item, repair=True)

    assert result.valid is False
    assert result.error is not None
    assert result.error.code is ErrorCode.SOURCE_UNAVAILABLE_FOR_REPAIR
    assert result.warnings == (warning,)


def test_read_only_production_inspects_valid_journal_without_write_lock(
    tmp_path: Path,
) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    _generated_dir, _article, manifest = _generated(item)
    journal = Journal(
        run_id="old-run",
        operation=TransactionOperation.FULL_CONVERSION,
        state=JournalState.STAGING_CREATED,
        staging_dir=".staging-old-run",
        backup_dir=None,
        had_previous_generated=False,
        started_at=NOW,
        updated_at=NOW,
    )
    (item / ".transaction.json").write_text(journal.model_dump_json(), encoding="utf-8")
    inspection = RecoveryInspection(
        item_dir=item,
        journal_state=JournalState.STAGING_CREATED,
        requires_source_check=False,
        has_unique_backup=False,
        safe_action=RecoveryAction.RESTART_CONVERSION,
    )
    transactions = Mock()
    transactions.inspect_recovery_readonly.return_value = inspection
    manifests = Mock()
    manifests.load.return_value = manifest
    validator = Mock()
    validator.validate.return_value = ValidationResult(valid=True)
    verifier = Verifier(
        transactions=transactions,
        manifests=manifests,
        generated_validator=validator,
    )

    result = verifier.verify(item, repair=False)

    assert result.valid is False
    assert result.error is not None
    transactions.inspect_recovery_readonly.assert_called_once_with(item, tmp_path)
    transactions.apply_recovery.assert_not_called()


def test_transaction_readonly_inspection_does_not_mutate_tree(tmp_path: Path) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    staging = item / ".staging-old-run"
    staging.mkdir(parents=True)
    (staging / "partial.txt").write_bytes(b"partial")
    journal = Journal(
        run_id="old-run",
        operation=TransactionOperation.FULL_CONVERSION,
        state=JournalState.STAGING_CREATED,
        staging_dir=staging.name,
        backup_dir=None,
        had_previous_generated=False,
        started_at=NOW,
        updated_at=NOW,
    )
    (item / ".transaction.json").write_text(journal.model_dump_json(), encoding="utf-8")

    def snapshot() -> tuple[tuple[str, bytes | None], ...]:
        return tuple(
            (path.relative_to(tmp_path).as_posix(), path.read_bytes() if path.is_file() else None)
            for path in sorted(tmp_path.rglob("*"))
        )

    before = snapshot()
    inspection = TransactionManager().inspect_recovery_readonly(item, tmp_path)
    after = snapshot()

    assert inspection.safe_action is RecoveryAction.RESTART_CONVERSION
    assert after == before
    assert not list(tmp_path.rglob("*.lock"))


def test_production_manifest_migration_requires_explicit_compatibility_probe(
    tmp_path: Path,
) -> None:
    item = tmp_path / "_items" / "ABCD2345"
    generated = item / "generated"
    generated.mkdir(parents=True)
    payload = b'{"schema_version":0}'
    (generated / "manifest.json").write_bytes(payload)
    lock_service = Mock()
    identity = _identity(tmp_path)
    lock_service.acquire.return_value = identity
    lock_service.release.return_value = ReleaseResult(released=True)
    manifests = Mock()
    manifests.load.side_effect = ValueError("legacy")
    repair = Mock()
    verifier = Verifier(
        repair=repair,
        write_lock=lock_service,
        manifests=manifests,
        migration_probe=lambda value: value == payload,
        legacy_output_valid=lambda path, value: path == generated and value == payload,
    )

    result = verifier.verify(item, repair=True)

    assert result.decision is RepairDecision.MIGRATE_MANIFEST
    repair.assert_called_once_with(RepairDecision.MIGRATE_MANIFEST, item, identity)
