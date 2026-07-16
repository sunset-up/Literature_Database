from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from literature_pipeline.conversion.orchestrator import ConversionOrchestrator
from literature_pipeline.conversion.output_builder import PreparedOutput
from literature_pipeline.domain.contracts import (
    ConvertRequest,
    LockIdentity,
    PromotionResult,
    RecoveryAction,
    RecoveryInspection,
    RecoveryResult,
    RefreshRequest,
    TransactionHandle,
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
from literature_pipeline.domain.models import (
    ConverterIdentity,
    ExternalImagePolicy,
    ItemMetadata,
    MarkerResult,
    ResolvedAttachment,
    SelectedAttachment,
    SourceFileIdentity,
    SourceSnapshot,
)
from literature_pipeline.vault.frontmatter import metadata_fingerprint
from literature_pipeline.vault.manifest import (
    ConverterManifest,
    Manifest,
    ManifestItem,
    ManifestMetadata,
    ManifestOutputs,
)

KEY = "ABCD2345"
ATTACHMENT = "BCDE3456"
NOW = datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC)
SHA = "1" * 64


def _identity() -> ConverterIdentity:
    return ConverterIdentity(
        engine="marker",
        package_version="1.0",
        model_id="model",
        model_revision="2" * 64,
        config_hash="3" * 64,
        markdown_normalizer_version=1,
        asset_normalizer_version=1,
        frontmatter_schema_version=1,
        output_schema_version=1,
        external_image_policy=ExternalImagePolicy.ALLOW_WITH_WARNING,
        fingerprint_sha256="4" * 64,
    )


def _metadata(title: str = "Title") -> ItemMetadata:
    return ItemMetadata(
        item_key=KEY,
        title=title,
        authors=("Author",),
        year="2025",
        publication=None,
        doi=None,
        collection_keys=(),
        collection_paths=(),
    )


def _resolved(pdf: Path) -> ResolvedAttachment:
    value = pdf.stat()
    return ResolvedAttachment(
        attachment=SelectedAttachment(
            parent_item_key=KEY,
            attachment_key=ATTACHMENT,
            title="PDF",
            content_type="application/pdf",
            stored_filename=pdf.name,
            attachment_kind="stored",
            is_primary_full_text=True,
            accessible=True,
            source_path=pdf,
            source_identity=SourceFileIdentity(
                device=value.st_dev,
                inode=value.st_ino,
                size=value.st_size,
                mtime_ns=value.st_mtime_ns,
            ),
            selection_reason="only_stored_pdf",
        ),
        warnings=(),
    )


def _manifest(metadata: ItemMetadata, source: SourceSnapshot) -> Manifest:
    identity = _identity()
    return Manifest(
        schema_version=1,
        pipeline_version="0.1.0",
        item=ManifestItem(
            item_key=KEY,
            attachment_item_key=ATTACHMENT,
            selection_reason="only_stored_pdf",
        ),
        source=source,
        metadata=ManifestMetadata(
            fingerprint=metadata_fingerprint(metadata), collections=()
        ),
        converter=ConverterManifest.model_validate(identity.model_dump(mode="json")),
        outputs=ManifestOutputs(
            article_sha256="5" * 64, body_sha256="6" * 64, asset_count=0
        ),
        status="success",
        converted_at=NOW,
    )


def _problem(code: ErrorCode) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=code,
            message=code.value,
            suggestion="fix",
            retryable=False,
        )
    )


def _warning(code: WarningCode) -> WarningProblem:
    return WarningProblem(code=code, message=code.value, suggestion="review")


def _harness(tmp_path: Path, *, generated: bool = False) -> SimpleNamespace:
    vault = tmp_path / "vault"
    vault.mkdir()
    item_dir = vault / "_items" / KEY
    if generated:
        (item_dir / "generated").mkdir(parents=True)
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"%PDF-content")
    (tmp_path / "work" / KEY).mkdir(parents=True)
    resolved = _resolved(pdf)
    source = SourceSnapshot(
        size=pdf.stat().st_size,
        mtime_ns=pdf.stat().st_mtime_ns,
        sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(),
    )
    lock = LockIdentity(
        vault=vault,
        lock_path=tmp_path / "lock",
        run_id="run-1",
        pid=1,
        process_started_at=NOW,
        file_identity="identity",
    )
    calls: list[str] = []
    locks = Mock(spec=["assert_owned"])
    locks.assert_owned.side_effect = lambda *_: calls.append("lock")
    paths = Mock()
    paths.item_dir.return_value = item_dir
    transactions = Mock()
    transactions.inspect_recovery.return_value = RecoveryInspection(
        item_dir=item_dir,
        journal_state=None,
        requires_source_check=False,
        has_unique_backup=False,
        safe_action=RecoveryAction.NO_ACTION,
    )
    transactions.apply_recovery.return_value = RecoveryResult(action=RecoveryAction.NO_ACTION)
    transactions.begin.side_effect = lambda *args: (
        calls.append("begin")
        or TransactionHandle(
            run_id="run-1",
            operation=args[3],
            item_dir=item_dir,
            staging_dir=item_dir / ".staging-run-1",
            had_previous_generated=generated,
        )
    )
    transactions.promote.side_effect = lambda *_: calls.append("promote") or PromotionResult()
    attachments = Mock()
    attachments.resolve.return_value = resolved
    repository = Mock()
    repository.get_item.return_value = _metadata()
    converter = Mock()
    converter.identity.return_value = _identity()
    converter.convert.side_effect = lambda *_: calls.append("convert") or MarkerResult(
        markdown="body", metadata={}, images=()
    )
    manifests = Mock()
    manifests.load.return_value = _manifest(_metadata(), source)
    output_builder = Mock()
    prepared = PreparedOutput(
        article_bytes=b"article",
        assets=(),
        manifest=_manifest(_metadata(), source),
        warnings=(),
    )
    output_builder.prepare.side_effect = lambda *_: calls.append("prepare") or prepared
    metadata_sync = Mock()
    metadata_sync.prepare.return_value = prepared
    exporter = Mock()
    exporter.write_staging.side_effect = lambda *_: calls.append("write")
    generated_validator = Mock()
    generated_validator.validate.return_value = ValidationResult(valid=True)
    notes = Mock(return_value=SimpleNamespace(warnings=()))
    clock = Mock()
    clock.now.return_value = NOW
    orchestrator = ConversionOrchestrator(
        locks=locks,
        paths=paths,
        transactions=transactions,
        attachments=attachments,
        repository=repository,
        converter=converter,
        manifests=manifests,
        output_builder=output_builder,
        metadata_sync=metadata_sync,
        exporter=exporter,
        generated_validator=generated_validator,
        clock=clock,
        notes_initializer=notes,
    )
    return SimpleNamespace(**locals())


def test_matching_fingerprints_skip_without_marker(tmp_path: Path) -> None:
    h = _harness(tmp_path, generated=True)
    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
    )
    assert outcome.kind == "skipped"
    assert outcome.reason == "fingerprints_match"
    h.converter.convert.assert_not_called()
    h.transactions.begin.assert_not_called()


def test_matching_fingerprints_take_exactly_one_source_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = _harness(tmp_path, generated=True)
    snapshots: list[Path] = []

    def snapshot(
        path: Path, _expected: object, *, stable_copy: Path | None = None
    ) -> SourceSnapshot:
        snapshots.append(path)
        assert stable_copy == tmp_path / "work" / KEY / "source.pdf"
        return h.source

    monkeypatch.setattr(
        "literature_pipeline.conversion.orchestrator.snapshot_source_pdf", snapshot
    )
    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
    )
    assert outcome.kind == "skipped"
    assert snapshots == [h.pdf]


def test_full_conversion_prepares_before_begin_and_receives_workdir(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    workdir = tmp_path / "work" / KEY
    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, workdir
    )
    assert outcome.kind == "succeeded"
    assert h.calls == ["lock", "convert", "prepare", "begin", "write", "promote"]
    h.converter.convert.assert_called_once_with(workdir / "source.pdf", workdir)
    h.notes.assert_called_once()


def test_full_conversion_uses_snapshot_copy_when_source_is_replaced_before_marker(
    tmp_path: Path,
) -> None:
    h = _harness(tmp_path)
    original = h.pdf.read_bytes()
    workdir = tmp_path / "work" / KEY
    converted: list[bytes] = []

    def replace_original_then_convert(pdf_path: Path, marker_workdir: Path) -> MarkerResult:
        assert marker_workdir == workdir
        assert pdf_path == workdir / "source.pdf"
        h.pdf.unlink()
        h.pdf.write_bytes(b"%PDF-replacement")
        converted.append(pdf_path.read_bytes())
        return MarkerResult(markdown="body", metadata={}, images=())

    h.converter.convert.side_effect = replace_original_then_convert

    h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, workdir
    )

    source = h.output_builder.prepare.call_args.args[4]
    assert converted == [original]
    assert source.sha256 == hashlib.sha256(converted[0]).hexdigest()
    assert source.size == len(converted[0])
    assert h.pdf.read_bytes() == b"%PDF-replacement"


def test_marker_failure_leaves_no_transaction_evidence(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    h.converter.convert.side_effect = _problem(ErrorCode.MARKER_CONVERSION_FAILED)
    with pytest.raises(PipelineError) as exc_info:
        h.orchestrator.convert_one(
            ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
        )
    assert exc_info.value.problem.code is ErrorCode.MARKER_CONVERSION_FAILED
    h.transactions.begin.assert_not_called()


def test_normal_source_unavailable_stops_before_marker_and_transaction(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    h.attachments.resolve.side_effect = _problem(ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE)
    with pytest.raises(PipelineError) as exc_info:
        h.orchestrator.convert_one(
            ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
        )
    assert exc_info.value.problem.code is ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE
    h.converter.identity.assert_not_called()
    h.converter.convert.assert_not_called()
    h.transactions.begin.assert_not_called()


def test_output_preparation_failure_leaves_no_transaction_evidence(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    h.output_builder.prepare.side_effect = _problem(ErrorCode.MARKER_OUTPUT_INVALID)
    with pytest.raises(PipelineError):
        h.orchestrator.convert_one(
            ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
        )
    h.transactions.begin.assert_not_called()


def test_failure_after_begin_retains_transaction_evidence(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    h.exporter.write_staging.side_effect = _problem(ErrorCode.OUTPUT_ROOT_NOT_WRITABLE)
    with pytest.raises(PipelineError):
        h.orchestrator.convert_one(
            ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
        )
    h.transactions.begin.assert_called_once()
    h.transactions.promote.assert_not_called()


def test_automatic_metadata_refresh_never_calls_marker_convert(tmp_path: Path) -> None:
    h = _harness(tmp_path, generated=True)
    h.repository.get_item.return_value = _metadata("Changed")
    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
    )
    assert outcome.kind == "succeeded"
    h.converter.convert.assert_not_called()
    h.metadata_sync.prepare.assert_called_once()
    assert h.transactions.begin.call_args.args[3] is TransactionOperation.METADATA_REFRESH
    h.notes.assert_not_called()


def test_force_runs_full_conversion_even_when_fingerprints_match(tmp_path: Path) -> None:
    h = _harness(tmp_path, generated=True)
    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault, force=True),
        h.lock,
        tmp_path / "work" / KEY,
    )
    assert outcome.kind == "succeeded"
    h.converter.convert.assert_called_once()


def test_invalid_existing_output_is_never_skipped(tmp_path: Path) -> None:
    h = _harness(tmp_path, generated=True)
    h.generated_validator.validate.side_effect = [
        ValidationResult(
            valid=False,
            error=ErrorProblem(
                code=ErrorCode.ARTICLE_HASH_MISMATCH,
                message="changed",
                suggestion="convert",
                retryable=False,
            ),
        ),
        ValidationResult(valid=True),
    ]
    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
    )
    assert outcome.kind == "succeeded"
    h.converter.convert.assert_called_once()


def test_changed_converter_fingerprint_runs_full_conversion(tmp_path: Path) -> None:
    h = _harness(tmp_path, generated=True)
    h.converter.identity.return_value = _identity().model_copy(
        update={"fingerprint_sha256": "9" * 64}
    )
    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
    )
    assert outcome.kind == "succeeded"
    h.converter.convert.assert_called_once()


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("package_version", "2.0"),
        ("model_id", "other-model"),
        ("model_revision", "8" * 64),
        ("config_hash", "7" * 64),
        ("markdown_normalizer_version", 2),
        ("asset_normalizer_version", 2),
        ("frontmatter_schema_version", 2),
        ("output_schema_version", 2),
    ],
)
def test_each_converter_manifest_field_change_forces_full_conversion(
    tmp_path: Path, field: str, changed: str | int
) -> None:
    h = _harness(tmp_path, generated=True)
    manifest = h.manifests.load.return_value
    h.manifests.load.return_value = manifest.model_copy(
        update={"converter": manifest.converter.model_copy(update={field: changed})}
    )

    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
    )

    assert outcome.kind == "succeeded"
    h.converter.convert.assert_called_once()


def test_refresh_metadata_does_not_load_marker(tmp_path: Path) -> None:
    h = _harness(tmp_path, generated=True)
    outcome = h.orchestrator.refresh_metadata(
        RefreshRequest(item_key=KEY, vault=h.vault), h.lock
    )
    assert outcome.kind == "succeeded"
    h.converter.identity.assert_not_called()
    h.converter.convert.assert_not_called()
    assert h.transactions.begin.call_args.args[3] is TransactionOperation.METADATA_REFRESH


def test_refresh_missing_generated_fails_after_recovery_without_source_or_marker(
    tmp_path: Path,
) -> None:
    h = _harness(tmp_path)
    with pytest.raises(PipelineError) as exc_info:
        h.orchestrator.refresh_metadata(
            RefreshRequest(item_key=KEY, vault=h.vault), h.lock
        )
    assert exc_info.value.problem.code is ErrorCode.GENERATED_OUTPUT_NOT_FOUND
    h.transactions.apply_recovery.assert_called_once()
    h.attachments.resolve.assert_not_called()
    h.converter.identity.assert_not_called()


def test_refresh_checks_generated_after_recovery_restores_it(tmp_path: Path) -> None:
    h = _harness(tmp_path)

    def restore(*_args: object) -> RecoveryResult:
        (h.item_dir / "generated").mkdir(parents=True)
        return RecoveryResult(action=RecoveryAction.RESTORE_BACKUP)

    h.transactions.apply_recovery.side_effect = restore
    outcome = h.orchestrator.refresh_metadata(
        RefreshRequest(item_key=KEY, vault=h.vault), h.lock
    )
    assert outcome.kind == "succeeded"
    h.converter.identity.assert_not_called()
    h.converter.convert.assert_not_called()


def test_refresh_invalid_generated_never_begins_transaction(tmp_path: Path) -> None:
    h = _harness(tmp_path, generated=True)
    h.generated_validator.validate.return_value = ValidationResult(
        valid=False,
        error=ErrorProblem(
            code=ErrorCode.BODY_HASH_MISMATCH,
            message="changed",
            suggestion="convert",
            retryable=False,
        ),
    )
    with pytest.raises(PipelineError) as exc_info:
        h.orchestrator.refresh_metadata(
            RefreshRequest(item_key=KEY, vault=h.vault), h.lock
        )
    assert exc_info.value.problem.code is ErrorCode.BODY_HASH_MISMATCH
    h.transactions.begin.assert_not_called()


@pytest.mark.parametrize(
    "code",
    [
        ErrorCode.MISSING_PDF_ATTACHMENT,
        ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE,
        ErrorCode.PDF_SIGNATURE_INVALID,
    ],
)
def test_recovery_source_classifies_only_source_failures(
    tmp_path: Path, code: ErrorCode
) -> None:
    h = _harness(tmp_path)
    h.attachments.resolve.side_effect = _problem(code)
    resolved, context = h.orchestrator._resolve_recovery_source(
        ConvertRequest(item_key=KEY, vault=h.vault)
    )
    assert resolved is None
    assert context.accessible is False


def test_recovery_source_does_not_swallow_unrelated_error(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    h.attachments.resolve.side_effect = _problem(ErrorCode.INVALID_ATTACHMENT_KEY)
    with pytest.raises(PipelineError) as exc_info:
        h.orchestrator._resolve_recovery_source(ConvertRequest(item_key=KEY, vault=h.vault))
    assert exc_info.value.problem.code is ErrorCode.INVALID_ATTACHMENT_KEY


def test_recovery_finishes_before_normal_resolution_replays_source_error(
    tmp_path: Path,
) -> None:
    h = _harness(tmp_path)
    inspection = h.transactions.inspect_recovery.return_value
    h.transactions.inspect_recovery.return_value = inspection.model_copy(
        update={"requires_source_check": True}
    )
    h.attachments.resolve.side_effect = [
        _problem(ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE),
        _problem(ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE),
    ]
    with pytest.raises(PipelineError) as exc_info:
        h.orchestrator.convert_one(
            ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
        )
    assert exc_info.value.problem.code is ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE
    assert h.transactions.apply_recovery.call_args.args[1].accessible is False
    assert h.attachments.resolve.call_count == 2


def test_manual_recovery_stops_before_metadata_and_marker(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    h.transactions.apply_recovery.return_value = RecoveryResult(
        action=RecoveryAction.MANUAL_RECOVERY
    )
    with pytest.raises(PipelineError) as exc_info:
        h.orchestrator.convert_one(
            ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
        )
    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_RECOVERY_REQUIRED
    h.repository.get_item.assert_not_called()
    h.converter.identity.assert_not_called()


def test_full_conversion_warning_order_and_deduplication(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    recovery = _warning(WarningCode.RECOVERED_PREVIOUS_OUTPUT)
    attachment = _warning(WarningCode.PDF_METADATA_MISMATCH)
    output = _warning(WarningCode.EXTERNAL_ASSET_REFERENCE)
    staging = _warning(WarningCode.ORPHAN_ASSET_FOUND)
    promotion = _warning(WarningCode.BACKUP_CLEANUP_PENDING)
    notes = _warning(WarningCode.NOTES_INITIALIZATION_FAILED)
    startup = _warning(WarningCode.LOG_WRITE_WARNING)
    h.transactions.apply_recovery.return_value = RecoveryResult(
        action=RecoveryAction.NO_ACTION, warnings=(recovery,)
    )
    h.attachments.resolve.return_value = h.resolved.model_copy(
        update={"warnings": (attachment,)}
    )
    h.prepared = h.prepared.model_copy(update={"warnings": (output, attachment)})
    h.output_builder.prepare.return_value = h.prepared
    h.output_builder.prepare.side_effect = None
    h.generated_validator.validate.return_value = ValidationResult(
        valid=True, warnings=(staging,)
    )
    h.transactions.promote.side_effect = None
    h.transactions.promote.return_value = PromotionResult(warnings=(promotion,))
    h.notes.return_value = SimpleNamespace(warnings=(notes,))
    h.orchestrator.startup_warnings = (startup,)

    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
    )

    assert [warning.code for warning in outcome.warnings] == [
        WarningCode.RECOVERED_PREVIOUS_OUTPUT,
        WarningCode.PDF_METADATA_MISMATCH,
        WarningCode.EXTERNAL_ASSET_REFERENCE,
        WarningCode.ORPHAN_ASSET_FOUND,
        WarningCode.BACKUP_CLEANUP_PENDING,
        WarningCode.NOTES_INITIALIZATION_FAILED,
        WarningCode.LOG_WRITE_WARNING,
    ]


def test_full_conversion_has_exact_coordinator_call_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = _harness(tmp_path, generated=True)
    log: list[str] = []
    h.locks.assert_owned.side_effect = lambda *_: log.append("lock")
    h.transactions.inspect_recovery.side_effect = (
        lambda *_: log.append("inspect") or h.transactions.inspect_recovery.return_value
    )
    h.transactions.apply_recovery.side_effect = (
        lambda *_: log.append("apply") or RecoveryResult(action=RecoveryAction.NO_ACTION)
    )
    h.attachments.resolve.side_effect = lambda *_: log.append("resolve") or h.resolved
    monkeypatch.setattr(
        "literature_pipeline.conversion.orchestrator.snapshot_source_pdf",
        lambda *_, **__: log.append("snapshot") or h.source,
    )
    h.repository.get_item.side_effect = lambda *_: log.append("metadata") or _metadata()
    h.converter.identity.side_effect = lambda: log.append("identity") or _identity()
    h.manifests.load.side_effect = (
        lambda *_: log.append("load") or _manifest(_metadata(), h.source)
    )

    def validate(path: Path, _manifest_value: Manifest) -> ValidationResult:
        log.append("validate_staging" if path.name.startswith(".staging-") else "validate")
        return ValidationResult(valid=True)

    h.generated_validator.validate.side_effect = validate
    h.converter.convert.side_effect = (
        lambda *_: log.append("convert")
        or MarkerResult(markdown="body", metadata={}, images=())
    )
    h.output_builder.prepare.side_effect = lambda *_: log.append("prepare") or h.prepared
    original_begin = h.transactions.begin.side_effect
    h.transactions.begin.side_effect = lambda *args: log.append("begin") or original_begin(*args)
    h.exporter.write_staging.side_effect = lambda *_: log.append("write")
    h.transactions.mark_staging_validated.side_effect = lambda *_: log.append("mark")
    h.transactions.promote.side_effect = lambda *_: log.append("promote") or PromotionResult()
    h.notes.side_effect = lambda *_args, **_kwargs: log.append("notes") or SimpleNamespace(
        warnings=()
    )

    h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault, force=True),
        h.lock,
        tmp_path / "work" / KEY,
    )

    assert log == [
        "lock",
        "inspect",
        "apply",
        "resolve",
        "snapshot",
        "metadata",
        "identity",
        "load",
        "validate",
        "convert",
        "prepare",
        "begin",
        "write",
        "validate_staging",
        "mark",
        "promote",
        "notes",
    ]


def test_conditional_recovery_resolves_and_snapshots_once_before_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = _harness(tmp_path, generated=True)
    log: list[str] = []
    inspection = h.transactions.inspect_recovery.return_value.model_copy(
        update={"requires_source_check": True}
    )
    h.transactions.inspect_recovery.return_value = inspection
    h.attachments.resolve.side_effect = lambda *_: log.append("resolve") or h.resolved
    monkeypatch.setattr(
        "literature_pipeline.conversion.orchestrator.snapshot_source_pdf",
        lambda *_, **__: log.append("snapshot") or h.source,
    )

    def apply(_inspection, context, _lock):
        assert context.accessible is True
        log.append("apply")
        return RecoveryResult(action=RecoveryAction.NO_ACTION)

    h.transactions.apply_recovery.side_effect = apply
    outcome = h.orchestrator.convert_one(
        ConvertRequest(item_key=KEY, vault=h.vault), h.lock, tmp_path / "work" / KEY
    )
    assert outcome.kind == "skipped"
    assert log == ["resolve", "snapshot", "apply"]
    assert h.attachments.resolve.call_count == 1


def test_refresh_rejects_attachment_identity_change(tmp_path: Path) -> None:
    h = _harness(tmp_path, generated=True)
    manifest = _manifest(_metadata(), h.source)
    h.manifests.load.return_value = manifest.model_copy(
        update={
            "item": manifest.item.model_copy(update={"attachment_item_key": "CDEF4567"})
        }
    )
    with pytest.raises(PipelineError) as exc_info:
        h.orchestrator.refresh_metadata(
            RefreshRequest(item_key=KEY, vault=h.vault), h.lock
        )
    assert exc_info.value.problem.code is ErrorCode.ATTACHMENT_IDENTITY_CHANGED
    h.transactions.begin.assert_not_called()


@pytest.mark.parametrize(
    "source_update",
    [
        {"size": 999},
        {"mtime_ns": 999},
    ],
    ids=["size-changed", "mtime-changed"],
)
def test_refresh_rejects_same_bytes_with_changed_source_identity(
    tmp_path: Path, source_update: dict[str, int]
) -> None:
    h = _harness(tmp_path, generated=True)
    manifest = _manifest(_metadata(), h.source)
    h.manifests.load.return_value = manifest.model_copy(
        update={"source": manifest.source.model_copy(update=source_update)}
    )

    with pytest.raises(PipelineError) as exc_info:
        h.orchestrator.refresh_metadata(
            RefreshRequest(item_key=KEY, vault=h.vault), h.lock
        )

    assert exc_info.value.problem.code is ErrorCode.ATTACHMENT_IDENTITY_CHANGED
    h.transactions.begin.assert_not_called()
