from __future__ import annotations

from pathlib import Path

import pytest

from literature_pipeline.domain.contracts import (
    JournalState,
    RecoveryAction,
    RecoverySourceContext,
    TransactionOperation,
)
from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.domain.models import SourceSnapshot
from literature_pipeline.locking.write_lock import SimpleWriteLock
from literature_pipeline.vault.transaction import Journal, TransactionManager


@pytest.fixture
def case(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "r1", "convert")
    item = vault / "_items" / "ABCD2345"
    manager = TransactionManager(validate_generated=lambda path: (path / "valid").is_file())
    return vault, item, lock, manager


def _dir(path: Path, *, valid: bool = True) -> None:
    path.mkdir(parents=True)
    if valid:
        (path / "valid").write_text("yes", encoding="utf-8")


def _journal(
    item: Path,
    state: JournalState,
    *,
    previous: bool,
    run_id: str = "r1",
    recovery_evidence: str | None = None,
    operation: TransactionOperation = TransactionOperation.FULL_CONVERSION,
) -> Journal:
    journal = Journal(
        run_id=run_id,
        operation=operation,
        state=state,
        staging_dir=f".staging-{run_id}",
        backup_dir=f".backup-{run_id}" if previous else None,
        had_previous_generated=previous,
        recovery_evidence=recovery_evidence,
    )
    item.mkdir(parents=True, exist_ok=True)
    TransactionManager()._write_journal(item / ".transaction.json", journal)
    return journal


def test_journal_v2_has_timestamps_and_pending_applied_states(case) -> None:
    vault, _item, lock, manager = case
    handle = manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    journal = Journal.model_validate_json((handle.item_dir / ".transaction.json").read_bytes())
    assert journal.schema_version == 2
    assert journal.started_at <= journal.updated_at
    assert journal.backup_dir is None
    manager.mark_staging_validated(handle, lock)
    (handle.staging_dir / "valid").write_text("yes", encoding="utf-8")
    manager.promote(handle, lock)
    assert (handle.item_dir / "generated" / "valid").is_file()
    assert not (handle.item_dir / ".transaction.json").exists()


def test_promotion_replaces_existing_generated_and_preserves_notes_and_derived(case) -> None:
    vault, item, lock, manager = case
    _dir(item / "generated")
    (item / "generated" / "old").write_text("old", encoding="utf-8")
    (item / "notes.md").write_text("notes", encoding="utf-8")
    _dir(item / "derived", valid=False)
    (item / "derived" / "x").write_text("derived", encoding="utf-8")
    handle = manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    (handle.staging_dir / "valid").write_text("yes", encoding="utf-8")
    (handle.staging_dir / "new").write_text("new", encoding="utf-8")
    manager.mark_staging_validated(handle, lock)
    manager.promote(handle, lock)
    assert not (item / "generated" / "old").exists()
    assert (item / "generated" / "new").is_file()
    assert (item / "notes.md").read_text(encoding="utf-8") == "notes"
    assert (item / "derived" / "x").read_text(encoding="utf-8") == "derived"
    assert not list(item.glob(".backup-*"))


def test_invalid_promoted_output_rolls_back_previous_generated(case) -> None:
    vault, item, lock, manager = case
    _dir(item / "generated")
    (item / "generated" / "old").write_text("old", encoding="utf-8")
    handle = manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    (handle.staging_dir / "bad").write_text("bad", encoding="utf-8")
    manager.mark_staging_validated(handle, lock)
    with pytest.raises(PipelineError) as exc_info:
        manager.promote(handle, lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_PROMOTION_FAILED
    assert (item / "generated" / "old").is_file()
    journal = Journal.model_validate_json((item / ".transaction.json").read_bytes())
    assert journal.state is JournalState.ROLLBACK_COMPLETED


@pytest.mark.parametrize(
    ("state", "generated", "staging", "backup", "previous", "expected"),
    [
        ("staging_created", True, True, False, True, "restart_conversion"),
        ("staging_validated", True, True, False, True, "restart_conversion"),
        ("backup_move_pending", False, True, True, True, "restore_backup"),
        ("backup_moved", False, True, True, True, "restore_backup"),
        ("promotion_pending", True, False, True, True, "validate_promoted"),
        ("promoted", True, False, True, True, "validate_promoted"),
        ("backup_cleanup_pending", True, False, True, True, "validate_promoted"),
        ("rollback_pending", True, False, True, True, "restore_backup"),
        ("rollback_completed", True, False, False, True, "restart_conversion"),
        ("rollback_failed", True, True, True, True, "manual_recovery"),
        ("completed", True, False, False, False, "validate_completed"),
    ],
)
@pytest.mark.parametrize("operation", list(TransactionOperation))
def test_recovery_matrix(
    case, state, generated, staging, backup, previous, expected, operation
) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState(state), previous=previous, operation=operation)
    if generated:
        _dir(item / "generated")
        (item / "generated" / "role").write_bytes(b"generated-before")
    if staging:
        _dir(item / ".staging-r1")
    if backup:
        _dir(item / ".backup-r1")
        (item / ".backup-r1" / "role").write_bytes(b"backup-before")
    (item / "notes.md").write_bytes(b"user-notes\x00stable")
    _dir(item / "derived", valid=False)
    (item / "derived" / "index").write_bytes(b"derived\x00stable")
    inspection = manager.inspect_recovery(item, lock)
    result = manager.apply_recovery(inspection, None, lock)
    assert result.action is RecoveryAction(expected)
    assert (item / "notes.md").read_bytes() == b"user-notes\x00stable"
    assert (item / "derived" / "index").read_bytes() == b"derived\x00stable"
    if result.action is RecoveryAction.RESTORE_BACKUP:
        assert (item / "generated" / "role").read_bytes() == b"backup-before"
    elif generated and result.action is RecoveryAction.RESTART_CONVERSION:
        assert (item / "generated" / "role").read_bytes() == b"generated-before"


@pytest.mark.parametrize("operation", list(TransactionOperation))
@pytest.mark.parametrize(
    "boundary",
    [
        "before_journal",
        "after_journal_before_staging",
        "after_staging_before_article",
        "during_article",
        "before_manifest",
        "before_validation",
        "before_staging_validated_write",
        "after_staging_validated_write",
    ],
)
def test_pre_promotion_crash_boundaries_are_restartable(case, operation, boundary) -> None:
    _vault, item, lock, manager = case
    item.mkdir(parents=True)
    (item / "notes.md").write_bytes(b"notes")
    _dir(item / "derived", valid=False)
    (item / "derived" / "hash-source").write_bytes(b"derived")
    if boundary == "before_journal":
        inspection = manager.inspect_recovery(item, lock)
        assert manager.apply_recovery(inspection, None, lock).action is RecoveryAction.NO_ACTION
    else:
        state = (
            JournalState.STAGING_VALIDATED
            if boundary == "after_staging_validated_write"
            else JournalState.STAGING_CREATED
        )
        _journal(item, state, previous=False, operation=operation)
        if boundary != "after_journal_before_staging":
            staging = item / ".staging-r1"
            _dir(
                staging,
                valid=boundary
                in {
                    "before_validation",
                    "before_staging_validated_write",
                    "after_staging_validated_write",
                },
            )
            if boundary == "during_article":
                (staging / "article.md").write_bytes(b"partial")
            if boundary == "before_manifest":
                (staging / "article.md").write_bytes(b"article")
                _dir(staging / "assets", valid=False)
        result = manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)
        assert result.action is RecoveryAction.RESTART_CONVERSION
        assert not (item / ".staging-r1").exists()
    assert (item / "notes.md").read_bytes() == b"notes"
    assert (item / "derived" / "hash-source").read_bytes() == b"derived"


def test_staging_created_without_staging_archives_evidence_and_new_journal_references_it(
    case,
) -> None:
    vault, item, lock, manager = case
    _journal(item, JournalState.STAGING_CREATED, previous=False)
    inspection = manager.inspect_recovery(item, lock)
    result = manager.apply_recovery(inspection, None, lock)
    assert result.action is RecoveryAction.RESTART_CONVERSION
    evidence = item / ".transaction.recovery-r1.json"
    assert evidence.is_file()
    handle = manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    current = Journal.model_validate_json((item / ".transaction.json").read_bytes())
    assert current.recovery_evidence == evidence.name
    (handle.staging_dir / "valid").write_text("yes", encoding="utf-8")
    manager.mark_staging_validated(handle, lock)
    manager.promote(handle, lock)
    assert not evidence.exists()


def test_completed_invalid_two_phase_source_matrix_and_evidence_lifecycle(case) -> None:
    vault, item, lock, manager = case
    _journal(item, JournalState.COMPLETED, previous=False)
    _dir(item / "generated", valid=False)
    inspection = manager.inspect_recovery(item, lock)
    assert inspection.requires_source_check is True
    with pytest.raises(PipelineError) as exc_info:
        manager.apply_recovery(
            inspection, RecoverySourceContext(accessible=False), lock
        )
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_RECOVERY_REQUIRED
    assert (item / ".transaction.json").exists()

    source = SourceSnapshot(size=1, mtime_ns=1, sha256="a" * 64)
    result = manager.apply_recovery(
        manager.inspect_recovery(item, lock),
        RecoverySourceContext(accessible=True, source=source),
        lock,
    )
    assert result.action is RecoveryAction.RESTART_CONVERSION
    evidence = item / ".transaction.completed-invalid-r1.json"
    assert evidence.exists()
    handle = manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    assert Journal.model_validate_json(
        (item / ".transaction.json").read_bytes()
    ).recovery_evidence == evidence.name
    assert evidence.exists()  # a new failed conversion must retain evidence
    assert handle.staging_dir.exists()


@pytest.mark.parametrize("operation", list(TransactionOperation))
def test_completed_missing_generated_uses_two_phase_source_recovery(case, operation) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.COMPLETED, previous=False, operation=operation)
    inspection = manager.inspect_recovery(item, lock)
    assert inspection.requires_source_check is True
    assert inspection.source_required_reason == ErrorCode.COMPLETED_OUTPUT_INVALID.value
    with pytest.raises(PipelineError) as exc_info:
        manager.apply_recovery(inspection, RecoverySourceContext(accessible=False), lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_RECOVERY_REQUIRED
    assert (item / ".transaction.json").exists()

    source = RecoverySourceContext(
        accessible=True,
        source=SourceSnapshot(size=1, mtime_ns=1, sha256="c" * 64),
    )
    result = manager.apply_recovery(manager.inspect_recovery(item, lock), source, lock)
    assert result.action is RecoveryAction.RESTART_CONVERSION
    assert (item / ".transaction.completed-invalid-r1.json").exists()


@pytest.mark.parametrize("generated", [False, True])
def test_completed_invalid_or_missing_with_unique_backup_is_manual(case, generated) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.COMPLETED, previous=True)
    if generated:
        _dir(item / "generated", valid=False)
    _dir(item / ".backup-r1")
    inspection = manager.inspect_recovery(item, lock)
    assert inspection.requires_source_check is False
    assert manager.apply_recovery(inspection, None, lock).action is RecoveryAction.MANUAL_RECOVERY


def test_completed_invalid_with_backup_or_multiple_transaction_dirs_is_manual(case) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.COMPLETED, previous=True)
    _dir(item / "generated", valid=False)
    _dir(item / ".backup-r1")
    inspection = manager.inspect_recovery(item, lock)
    assert manager.apply_recovery(inspection, None, lock).action is RecoveryAction.MANUAL_RECOVERY
    _dir(item / ".backup-other")
    with pytest.raises(PipelineError) as exc_info:
        manager.inspect_recovery(item, lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_STATE_MISMATCH


@pytest.mark.parametrize("previous", [False, True])
def test_promotion_pending_before_rename_restarts_from_old_output(case, previous: bool) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.PROMOTION_PENDING, previous=previous)
    _dir(item / ".staging-r1")
    if previous:
        _dir(item / ".backup-r1")
    result = manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)
    expected = RecoveryAction.RESTORE_BACKUP if previous else RecoveryAction.RESTART_CONVERSION
    assert result.action is expected
    assert (item / "generated").exists() is previous


def test_first_promotion_pending_with_generated_and_staging_discards_both(case) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.PROMOTION_PENDING, previous=False)
    _dir(item / "generated", valid=False)
    _dir(item / ".staging-r1", valid=False)
    result = manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)
    assert result.action is RecoveryAction.RESTART_CONVERSION
    assert not (item / "generated").exists()
    assert not (item / ".staging-r1").exists()


@pytest.mark.parametrize(
    "state",
    [JournalState.STAGING_VALIDATED, JournalState.COMPLETED],
)
def test_recovery_rejects_missing_or_leftover_transaction_directory(case, state) -> None:
    _vault, item, lock, manager = case
    _journal(item, state, previous=False)
    if state is JournalState.COMPLETED:
        _dir(item / "generated", valid=False)
        _dir(item / ".staging-r1", valid=False)
    with pytest.raises(PipelineError) as exc_info:
        manager.inspect_recovery(item, lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_STATE_MISMATCH


@pytest.mark.parametrize(
    ("state", "generated", "staging", "backup"),
    [
        (JournalState.PROMOTED, True, True, True),
        (JournalState.BACKUP_CLEANUP_PENDING, True, True, True),
        (JournalState.ROLLBACK_COMPLETED, True, False, True),
        (JournalState.BACKUP_MOVED, True, True, True),
        (JournalState.BACKUP_MOVE_PENDING, True, True, True),
    ],
)
def test_state_classifier_rejects_unaccounted_transaction_directories(
    case, state, generated, staging, backup
) -> None:
    _vault, item, lock, manager = case
    _journal(item, state, previous=True)
    if generated:
        _dir(item / "generated")
    if staging:
        _dir(item / ".staging-r1")
    if backup:
        _dir(item / ".backup-r1")
    with pytest.raises(PipelineError) as exc_info:
        manager.inspect_recovery(item, lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_STATE_MISMATCH


def test_rollback_failed_preserves_entire_scene(case) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.ROLLBACK_FAILED, previous=True)
    _dir(item / "generated", valid=False)
    _dir(item / ".staging-r1", valid=False)
    _dir(item / ".backup-r1")
    before = sorted(path.name for path in item.iterdir())
    result = manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)
    assert result.action is RecoveryAction.MANUAL_RECOVERY
    assert sorted(path.name for path in item.iterdir()) == before


@pytest.mark.parametrize("operation", list(TransactionOperation))
@pytest.mark.parametrize(
    "state",
    [
        JournalState.BACKUP_MOVE_PENDING,
        JournalState.BACKUP_MOVED,
        JournalState.PROMOTION_PENDING,
        JournalState.ROLLBACK_PENDING,
    ],
)
def test_invalid_unique_backup_transitions_to_rollback_failed(
    case, operation, state
) -> None:
    _vault, item, lock, manager = case
    _journal(item, state, previous=True, operation=operation)
    if state in {
        JournalState.BACKUP_MOVE_PENDING,
        JournalState.BACKUP_MOVED,
        JournalState.PROMOTION_PENDING,
    }:
        _dir(item / ".staging-r1", valid=False)
    _dir(item / ".backup-r1", valid=False)
    (item / "notes.md").write_bytes(b"notes-stable")
    _dir(item / "derived", valid=False)
    (item / "derived" / "stable").write_bytes(b"derived-stable")
    with pytest.raises(PipelineError) as exc_info:
        manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_ROLLBACK_FAILED
    journal = Journal.model_validate_json((item / ".transaction.json").read_bytes())
    assert journal.state is JournalState.ROLLBACK_FAILED
    assert (item / "notes.md").read_bytes() == b"notes-stable"
    assert (item / "derived" / "stable").read_bytes() == b"derived-stable"


@pytest.mark.parametrize("operation", list(TransactionOperation))
@pytest.mark.parametrize("staging_exists", [False, True])
@pytest.mark.parametrize("generated_shape", ["absent", "valid_new", "invalid_new"])
def test_rollback_pending_before_backup_rename_resumes_old_output_first(
    case, operation, staging_exists, generated_shape
) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.ROLLBACK_PENDING, previous=True, operation=operation)
    if generated_shape != "absent":
        _dir(item / "generated", valid=generated_shape == "valid_new")
        (item / "generated" / "role").write_bytes(b"new-output")
    if staging_exists:
        _dir(item / ".staging-r1", valid=False)
        (item / ".staging-r1" / "partial").write_bytes(b"partial")
    _dir(item / ".backup-r1")
    (item / ".backup-r1" / "role").write_bytes(b"old-output")
    (item / "notes.md").write_bytes(b"notes-stable")
    _dir(item / "derived", valid=False)
    (item / "derived" / "stable").write_bytes(b"derived-stable")

    result = manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)

    assert result.action is RecoveryAction.RESTORE_BACKUP
    assert (item / "generated" / "role").read_bytes() == b"old-output"
    assert not (item / ".backup-r1").exists()
    assert not (item / ".staging-r1").exists()
    assert not (item / ".transaction.json").exists()
    assert (item / "notes.md").read_bytes() == b"notes-stable"
    assert (item / "derived" / "stable").read_bytes() == b"derived-stable"


@pytest.mark.parametrize("operation", list(TransactionOperation))
@pytest.mark.parametrize("staging_exists", [False, True])
def test_rollback_pending_after_backup_rename_finishes_applied_rollback(
    case, operation, staging_exists
) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.ROLLBACK_PENDING, previous=True, operation=operation)
    _dir(item / "generated")
    (item / "generated" / "role").write_bytes(b"restored-old-output")
    if staging_exists:
        _dir(item / ".staging-r1", valid=False)
    result = manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)
    assert result.action is RecoveryAction.RESTORE_BACKUP
    assert (item / "generated" / "role").read_bytes() == b"restored-old-output"
    assert not (item / ".staging-r1").exists()
    assert not (item / ".transaction.json").exists()


@pytest.mark.parametrize("operation", list(TransactionOperation))
@pytest.mark.parametrize("staging_exists", [False, True])
@pytest.mark.parametrize("generated_shape", ["absent", "invalid"])
def test_rollback_pending_without_backup_rejects_unverifiable_applied_rollback(
    case, operation, staging_exists, generated_shape
) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.ROLLBACK_PENDING, previous=True, operation=operation)
    if generated_shape == "invalid":
        _dir(item / "generated", valid=False)
        (item / "generated" / "unknown").write_bytes(b"unknown-output")
    if staging_exists:
        _dir(item / ".staging-r1", valid=False)
    before = sorted(path.name for path in item.iterdir())
    result = manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)
    assert result.action is RecoveryAction.MANUAL_RECOVERY
    journal = Journal.model_validate_json((item / ".transaction.json").read_bytes())
    assert journal.state is JournalState.ROLLBACK_FAILED
    assert sorted(path.name for path in item.iterdir()) == before


@pytest.mark.parametrize(
    ("previous", "expected_state"),
    [
        (False, JournalState.PROMOTION_PENDING),
        (True, JournalState.BACKUP_MOVE_PENDING),
    ],
)
def test_crash_at_directory_rename_preserves_pending_journal(
    case, previous: bool, expected_state: JournalState, mocker
) -> None:
    vault, item, lock, manager = case
    if previous:
        _dir(item / "generated")
    handle = manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    (handle.staging_dir / "valid").write_text("yes", encoding="utf-8")
    manager.mark_staging_validated(handle, lock)
    mocker.patch(
        "literature_pipeline.vault._directory_handle.ParentDirectoryHandle.rename_child",
        side_effect=OSError("crash boundary"),
    )
    with pytest.raises(PipelineError):
        manager.promote(handle, lock)
    journal = Journal.model_validate_json((item / ".transaction.json").read_bytes())
    assert journal.state is expected_state


def test_completed_invalid_evidence_is_removed_only_after_new_valid_commit(case) -> None:
    vault, item, lock, manager = case
    _journal(item, JournalState.COMPLETED, previous=False)
    _dir(item / "generated", valid=False)
    source = RecoverySourceContext(
        accessible=True,
        source=SourceSnapshot(size=1, mtime_ns=1, sha256="b" * 64),
    )
    manager.apply_recovery(manager.inspect_recovery(item, lock), source, lock)
    evidence = item / ".transaction.completed-invalid-r1.json"
    assert evidence.exists()
    handle = manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    (handle.staging_dir / "valid").write_text("yes", encoding="utf-8")
    manager.mark_staging_validated(handle, lock)
    manager.promote(handle, lock)
    assert not evidence.exists()
    assert (item / "generated" / "valid").exists()


@pytest.mark.parametrize("bad", ["mismatched_run", "multiple_staging", "corrupt"])
@pytest.mark.parametrize("operation", list(TransactionOperation))
def test_recovery_rejects_ambiguous_or_corrupt_evidence(
    case, bad: str, operation
) -> None:
    _vault, item, lock, manager = case
    if bad == "corrupt":
        item.mkdir(parents=True)
        (item / ".transaction.json").write_text("{", encoding="utf-8")
    else:
        _journal(
            item,
            JournalState.STAGING_CREATED,
            previous=False,
            operation=operation,
        )
        _dir(item / ".staging-other")
        if bad == "multiple_staging":
            _dir(item / ".staging-another")
    with pytest.raises(PipelineError) as exc_info:
        manager.inspect_recovery(item, lock)
    assert exc_info.value.problem.code in {
        ErrorCode.TRANSACTION_JOURNAL_INVALID,
        ErrorCode.TRANSACTION_STATE_MISMATCH,
    }
    assert (item / ".transaction.json").exists()


def test_truncated_tmp_does_not_override_formal_journal(case) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.STAGING_CREATED, previous=False)
    (item / ".transaction.json.tmp").write_text("{", encoding="utf-8")
    inspection = manager.inspect_recovery(item, lock)
    assert inspection.journal_state is JournalState.STAGING_CREATED


def test_invalid_recovery_evidence_reference_preserves_formal_journal(case) -> None:
    _vault, item, lock, manager = case
    _journal(
        item,
        JournalState.COMPLETED,
        previous=False,
        recovery_evidence="../escape.json",
    )
    _dir(item / "generated")
    with pytest.raises(PipelineError) as exc_info:
        manager.inspect_recovery(item, lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_JOURNAL_INVALID
    assert (item / ".transaction.json").exists()


def test_recovery_preserves_notes_and_derived_bytes(case) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.BACKUP_MOVED, previous=True)
    _dir(item / ".staging-r1")
    _dir(item / ".backup-r1")
    (item / "notes.md").write_bytes(b"notes")
    _dir(item / "derived", valid=False)
    (item / "derived" / "data").write_bytes(b"derived")
    manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)
    assert (item / "notes.md").read_bytes() == b"notes"
    assert (item / "derived" / "data").read_bytes() == b"derived"


@pytest.mark.parametrize("target", ["journal", "generated", "staging", "backup", "evidence"])
def test_recovery_rejects_same_name_physical_replacement_between_inspect_and_apply(
    case, target
) -> None:
    _vault, item, lock, manager = case
    if target == "generated":
        _journal(item, JournalState.COMPLETED, previous=False)
        _dir(item / "generated")
    elif target == "backup":
        _journal(item, JournalState.BACKUP_MOVED, previous=True)
        _dir(item / ".staging-r1", valid=False)
        _dir(item / ".backup-r1")
    else:
        evidence = ".transaction.completed-invalid-old.json" if target == "evidence" else None
        _journal(
            item,
            JournalState.STAGING_CREATED,
            previous=False,
            recovery_evidence=evidence,
        )
        if target == "staging":
            _dir(item / ".staging-r1", valid=False)
        if evidence:
            (item / evidence).write_bytes(b"evidence")
    inspection = manager.inspect_recovery(item, lock)
    names = {
        "journal": ".transaction.json",
        "generated": "generated",
        "staging": ".staging-r1",
        "backup": ".backup-r1",
        "evidence": ".transaction.completed-invalid-old.json",
    }
    path = item / names[target]
    displaced = item.parent / f"{item.name}-{target}-displaced"
    if path.is_dir():
        path.replace(displaced)
        _dir(path, valid=target in {"generated", "backup"})
    else:
        payload = path.read_bytes()
        path.replace(displaced)
        path.write_bytes(payload)
    with pytest.raises(PipelineError) as exc_info:
        manager.apply_recovery(inspection, None, lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_STATE_MISMATCH
    assert path.exists()


def test_backup_cleanup_partial_failure_never_rolls_back_valid_promoted_output(
    case, mocker
) -> None:
    vault, item, lock, manager = case
    _dir(item / "generated")
    (item / "generated" / "old").write_bytes(b"old")
    handle = manager.begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    (handle.staging_dir / "valid").write_bytes(b"yes")
    (handle.staging_dir / "new").write_bytes(b"new")
    manager.mark_staging_validated(handle, lock)

    from literature_pipeline.vault._directory_handle import ParentDirectoryHandle

    original = ParentDirectoryHandle.remove_tree

    def fail_after_partial_delete(parent, name: str) -> None:
        if name == ".backup-r1":
            backup = item / name
            (backup / "valid").unlink()
            raise OSError("partial backup cleanup failure")
        original(parent, name)

    mocker.patch.object(
        ParentDirectoryHandle,
        "remove_tree",
        autospec=True,
        side_effect=fail_after_partial_delete,
    )
    with pytest.raises(PipelineError) as exc_info:
        manager.promote(handle, lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_RECOVERY_REQUIRED
    assert (item / "generated" / "new").read_bytes() == b"new"
    assert not (item / "generated" / "old").exists()
    assert (item / ".backup-r1" / "old").read_bytes() == b"old"
    journal = Journal.model_validate_json((item / ".transaction.json").read_bytes())
    assert journal.state is JournalState.BACKUP_CLEANUP_PENDING
    mocker.stopall()
    recovery = manager.apply_recovery(manager.inspect_recovery(item, lock), None, lock)
    assert recovery.action is RecoveryAction.VALIDATE_PROMOTED
    assert (item / "generated" / "new").read_bytes() == b"new"
    assert not (item / ".backup-r1").exists()


def test_recovery_handler_rechecks_identity_after_final_journal_read(case, mocker) -> None:
    _vault, item, lock, manager = case
    _journal(item, JournalState.STAGING_CREATED, previous=False)
    _dir(item / ".staging-r1", valid=False)
    inspection = manager.inspect_recovery(item, lock)
    original = manager._read_journal

    def swap_after_read(path: Path, parent_handle=None):
        journal = original(path, parent_handle)
        manager._recovery_expected[".staging-r1"] = (-1,)
        return journal

    mocker.patch.object(manager, "_read_journal", side_effect=swap_after_read)
    with pytest.raises(PipelineError) as exc_info:
        manager.apply_recovery(inspection, None, lock)
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_STATE_MISMATCH
    assert (item / ".transaction.json").exists()
    assert (item / ".staging-r1").exists()
