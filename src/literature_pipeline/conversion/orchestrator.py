from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from literature_pipeline.conversion.output_builder import OutputBuilder, PreparedOutput
from literature_pipeline.conversion.source_snapshot import snapshot_source_pdf
from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.contracts import (
    ConvertRequest,
    LockIdentity,
    NotesInitializationResult,
    PromotionResult,
    RecoveryAction,
    RecoveryInspection,
    RecoveryResult,
    RecoverySourceContext,
    RefreshRequest,
    TransactionHandle,
    TransactionOperation,
    ValidationResult,
)
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError, WarningProblem
from literature_pipeline.domain.models import (
    ConverterIdentity,
    ItemMetadata,
    MarkerResult,
    ResolvedAttachment,
    SourceSnapshot,
)
from literature_pipeline.domain.warnings import merge_warnings
from literature_pipeline.vault.frontmatter import metadata_fingerprint
from literature_pipeline.vault.manifest import (
    ConverterManifest,
    IncrementalDecision,
    Manifest,
    decide_incremental,
)


class ItemOutcome(StrictModel):
    kind: Literal["succeeded", "skipped"]
    item_key: str
    reason: Literal["fingerprints_match"] | None = None
    warnings: tuple[WarningProblem, ...] = ()


class LockPort(Protocol):
    def assert_owned(self, lock: LockIdentity, vault: Path) -> None: ...


class PathPort(Protocol):
    def item_dir(self, vault: Path, item_key: str) -> Path: ...


class TransactionPort(Protocol):
    def inspect_recovery(self, item_dir: Path, lock: LockIdentity) -> RecoveryInspection: ...

    def apply_recovery(
        self,
        inspection: RecoveryInspection,
        source: RecoverySourceContext | None,
        lock: LockIdentity,
    ) -> RecoveryResult: ...

    def begin(
        self,
        vault: Path,
        item_key: str,
        run_id: str,
        operation: TransactionOperation,
        lock: LockIdentity,
    ) -> TransactionHandle: ...

    def mark_staging_validated(self, handle: TransactionHandle, lock: LockIdentity) -> None: ...

    def promote(self, handle: TransactionHandle, lock: LockIdentity) -> PromotionResult: ...


class AttachmentPort(Protocol):
    def resolve(self, item_key: str, attachment_key: str | None) -> ResolvedAttachment: ...


class RepositoryPort(Protocol):
    def get_item(self, item_key: str) -> ItemMetadata: ...


class ConverterPort(Protocol):
    def identity(self) -> ConverterIdentity: ...

    def convert(self, pdf_path: Path, workdir: Path) -> MarkerResult: ...


class ManifestPort(Protocol):
    def load(self, generated_dir: Path) -> Manifest: ...


class MetadataSyncPort(Protocol):
    def prepare(
        self,
        generated_dir: Path,
        metadata: ItemMetadata,
        source: SourceSnapshot,
        refreshed_at: datetime,
    ) -> PreparedOutput: ...


class ExporterPort(Protocol):
    def write_staging(
        self, handle: TransactionHandle, prepared: PreparedOutput, lock: LockIdentity
    ) -> None: ...


class GeneratedValidatorPort(Protocol):
    def validate(self, generated_dir: Path, manifest: Manifest) -> ValidationResult: ...


class ClockPort(Protocol):
    def now(self) -> datetime: ...


NotesInitializer = Callable[..., NotesInitializationResult]


def _error(code: ErrorCode, message: str, suggestion: str) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=code,
            message=message,
            suggestion=suggestion,
            retryable=False,
        )
    )


class ConversionOrchestrator:
    def __init__(
        self,
        *,
        locks: LockPort,
        paths: PathPort,
        transactions: TransactionPort,
        attachments: AttachmentPort,
        repository: RepositoryPort,
        converter: ConverterPort,
        manifests: ManifestPort,
        output_builder: OutputBuilder,
        metadata_sync: MetadataSyncPort,
        exporter: ExporterPort,
        generated_validator: GeneratedValidatorPort,
        clock: ClockPort,
        notes_initializer: NotesInitializer,
        startup_warnings: tuple[WarningProblem, ...] = (),
    ) -> None:
        self.locks = locks
        self.paths = paths
        self.transactions = transactions
        self.attachments = attachments
        self.repository = repository
        self.converter = converter
        self.manifests = manifests
        self.output_builder = output_builder
        self.metadata_sync = metadata_sync
        self.exporter = exporter
        self.generated_validator = generated_validator
        self.clock = clock
        self.notes_initializer = notes_initializer
        self.startup_warnings = startup_warnings

    def convert_one(
        self, request: ConvertRequest, lock: LockIdentity, workdir: Path
    ) -> ItemOutcome:
        self.locks.assert_owned(lock, request.vault)
        stable_pdf = workdir / "source.pdf"
        item_dir = self.paths.item_dir(request.vault, request.item_key)
        inspection = self.transactions.inspect_recovery(item_dir, lock)
        resolved: ResolvedAttachment | None = None
        source: SourceSnapshot | None = None
        source_context: RecoverySourceContext | None = None
        if inspection.requires_source_check:
            resolved, source_context = self._resolve_recovery_source(
                request, stable_copy=stable_pdf
            )
            source = source_context.source
        recovery = self.transactions.apply_recovery(inspection, source_context, lock)
        self._require_automatic_recovery(recovery)
        if resolved is None:
            resolved = self.attachments.resolve(request.item_key, request.attachment_key)
            source = snapshot_source_pdf(
                resolved.attachment.source_path,
                resolved.attachment,
                stable_copy=stable_pdf,
            )
        assert source is not None
        metadata = self.repository.get_item(request.item_key)
        identity = self.converter.identity()
        decision, existing_validation, historical = self._decide(
            item_dir,
            metadata,
            resolved,
            source,
            identity,
            force=request.force,
            recovery=inspection,
        )
        if decision is IncrementalDecision.SKIP:
            warnings = merge_warnings(
                recovery.warnings,
                resolved.warnings,
                existing_validation.warnings,
                self.startup_warnings,
            )
            return ItemOutcome(
                kind="skipped",
                item_key=request.item_key,
                reason="fingerprints_match",
                warnings=warnings,
            )
        if decision is IncrementalDecision.METADATA_REFRESH:
            return self._refresh(
                request,
                lock,
                item_dir,
                metadata,
                resolved,
                source,
                recovery.warnings,
                existing_validation.warnings,
            )
        return self._full_conversion(
            request,
            lock,
            item_dir,
            metadata,
            resolved,
            source,
            identity,
            recovery.warnings,
            workdir,
            had_historical_success_manifest=historical,
        )

    def refresh_metadata(
        self, request: RefreshRequest, lock: LockIdentity
    ) -> ItemOutcome:
        self.locks.assert_owned(lock, request.vault)
        item_dir = self.paths.item_dir(request.vault, request.item_key)
        inspection = self.transactions.inspect_recovery(item_dir, lock)
        resolved: ResolvedAttachment | None = None
        source: SourceSnapshot | None = None
        source_context: RecoverySourceContext | None = None
        if inspection.requires_source_check:
            resolved, source_context = self._resolve_recovery_source(request)
            source = source_context.source
        recovery = self.transactions.apply_recovery(inspection, source_context, lock)
        self._require_automatic_recovery(recovery)
        generated = item_dir / "generated"
        if not generated.is_dir():
            raise _error(
                ErrorCode.GENERATED_OUTPUT_NOT_FOUND,
                "Generated output does not exist.",
                "Run a full conversion before refreshing metadata.",
            )
        if resolved is None:
            resolved = self.attachments.resolve(request.item_key, request.attachment_key)
            source = snapshot_source_pdf(
                resolved.attachment.source_path, resolved.attachment
            )
        assert source is not None
        metadata = self.repository.get_item(request.item_key)
        manifest = self.manifests.load(generated)
        existing_validation = self.generated_validator.validate(generated, manifest)
        existing_validation.raise_for_error()
        if (
            manifest.item.attachment_item_key != resolved.attachment.attachment_key
            or manifest.source != source
        ):
            raise _error(
                ErrorCode.ATTACHMENT_IDENTITY_CHANGED,
                "The source attachment identity changed.",
                "Run a full conversion for this item.",
            )
        return self._refresh(
            request,
            lock,
            item_dir,
            metadata,
            resolved,
            source,
            recovery.warnings,
            existing_validation.warnings,
        )

    def _resolve_recovery_source(
        self,
        request: ConvertRequest | RefreshRequest,
        *,
        stable_copy: Path | None = None,
    ) -> tuple[ResolvedAttachment | None, RecoverySourceContext]:
        try:
            resolved = self.attachments.resolve(request.item_key, request.attachment_key)
            source = snapshot_source_pdf(
                resolved.attachment.source_path,
                resolved.attachment,
                stable_copy=stable_copy,
            )
            return resolved, RecoverySourceContext(accessible=True, source=source)
        except PipelineError as exc:
            if exc.problem.code in {
                ErrorCode.MISSING_PDF_ATTACHMENT,
                ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE,
                ErrorCode.PDF_SIGNATURE_INVALID,
            }:
                return None, RecoverySourceContext(accessible=False, source=None)
            raise

    def _decide(
        self,
        item_dir: Path,
        metadata: ItemMetadata,
        resolved: ResolvedAttachment,
        source: SourceSnapshot,
        identity: ConverterIdentity,
        *,
        force: bool,
        recovery: RecoveryInspection,
    ) -> tuple[IncrementalDecision, ValidationResult, bool]:
        generated = item_dir / "generated"
        empty_validation = ValidationResult(valid=True)
        historical = bool(recovery.recovery_evidence or recovery.has_unique_backup)
        if not generated.is_dir():
            return IncrementalDecision.FULL_CONVERSION, empty_validation, historical
        try:
            manifest = self.manifests.load(generated)
        except PipelineError as exc:
            if exc.problem.code is not ErrorCode.MARKER_OUTPUT_INVALID:
                raise
            return IncrementalDecision.FULL_CONVERSION, empty_validation, historical
        historical = manifest.status == "success" or historical
        validation = self.generated_validator.validate(generated, manifest)
        current_converter = ConverterManifest.model_validate(
            identity.model_dump(mode="json")
        )
        if manifest.converter != current_converter:
            return IncrementalDecision.FULL_CONVERSION, validation, historical
        decision = decide_incremental(
            manifest=manifest,
            attachment_item_key=resolved.attachment.attachment_key,
            source_sha256=source.sha256,
            converter_fingerprint=identity.fingerprint_sha256,
            metadata_fingerprint=metadata_fingerprint(metadata),
            article_valid=validation.valid,
            body_valid=validation.valid,
            resources_valid=validation.valid,
            force=force,
        )
        return decision, validation, historical

    def _refresh(
        self,
        request: ConvertRequest | RefreshRequest,
        lock: LockIdentity,
        item_dir: Path,
        metadata: ItemMetadata,
        resolved: ResolvedAttachment,
        source: SourceSnapshot,
        recovery_warnings: tuple[WarningProblem, ...],
        existing_warnings: tuple[WarningProblem, ...],
    ) -> ItemOutcome:
        prepared = self.metadata_sync.prepare(
            item_dir / "generated", metadata, source, self.clock.now()
        )
        handle = self.transactions.begin(
            request.vault,
            request.item_key,
            lock.run_id,
            TransactionOperation.METADATA_REFRESH,
            lock,
        )
        self.exporter.write_staging(handle, prepared, lock)
        staging_validation = self.generated_validator.validate(
            handle.staging_dir, prepared.manifest
        )
        staging_validation.raise_for_error()
        self.transactions.mark_staging_validated(handle, lock)
        promotion = self.transactions.promote(handle, lock)
        warnings = merge_warnings(
            recovery_warnings,
            resolved.warnings,
            existing_warnings,
            prepared.warnings,
            staging_validation.warnings,
            promotion.warnings,
            self.startup_warnings,
        )
        return ItemOutcome(kind="succeeded", item_key=request.item_key, warnings=warnings)

    def _full_conversion(
        self,
        request: ConvertRequest,
        lock: LockIdentity,
        item_dir: Path,
        metadata: ItemMetadata,
        resolved: ResolvedAttachment,
        source: SourceSnapshot,
        identity: ConverterIdentity,
        recovery_warnings: tuple[WarningProblem, ...],
        workdir: Path,
        *,
        had_historical_success_manifest: bool,
    ) -> ItemOutcome:
        marker_result = self.converter.convert(workdir / "source.pdf", workdir)
        prepared = self.output_builder.prepare(
            marker_result,
            metadata,
            resolved.attachment,
            identity,
            source,
            self.clock.now(),
        )
        handle = self.transactions.begin(
            request.vault,
            request.item_key,
            lock.run_id,
            TransactionOperation.FULL_CONVERSION,
            lock,
        )
        self.exporter.write_staging(handle, prepared, lock)
        staging_validation = self.generated_validator.validate(
            handle.staging_dir, prepared.manifest
        )
        staging_validation.raise_for_error()
        self.transactions.mark_staging_validated(handle, lock)
        promotion = self.transactions.promote(handle, lock)
        notes = self.notes_initializer(
            item_dir,
            request.item_key,
            lock,
            full_conversion_committed=True,
            had_historical_success_manifest=had_historical_success_manifest,
        )
        warnings = merge_warnings(
            recovery_warnings,
            resolved.warnings,
            prepared.warnings,
            staging_validation.warnings,
            promotion.warnings,
            notes.warnings,
            self.startup_warnings,
        )
        return ItemOutcome(kind="succeeded", item_key=request.item_key, warnings=warnings)

    @staticmethod
    def _require_automatic_recovery(recovery: RecoveryResult) -> None:
        if recovery.action is RecoveryAction.MANUAL_RECOVERY:
            raise _error(
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                "The interrupted transaction requires manual recovery.",
                "Inspect the retained transaction evidence before retrying.",
            )
