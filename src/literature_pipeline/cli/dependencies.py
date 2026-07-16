from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import platformdirs

from literature_pipeline.config import Settings
from literature_pipeline.conversion.markdown import MarkerMarkdownNormalizer
from literature_pipeline.conversion.marker_adapter import MarkerAdapter, MarkerRuntimeInspector
from literature_pipeline.conversion.model_fingerprint import ModelFingerprintCache
from literature_pipeline.conversion.orchestrator import ConversionOrchestrator, ItemOutcome
from literature_pipeline.conversion.output_builder import OutputBuilder
from literature_pipeline.domain.contracts import ConvertRequest, LockIdentity, RefreshRequest
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError, WarningProblem
from literature_pipeline.domain.models import ExternalImagePolicy, ResolvedAttachment, ZoteroKey
from literature_pipeline.logging_config import configure_logging
from literature_pipeline.vault.exporter import VaultExporter
from literature_pipeline.vault.generated_validator import GeneratedOutputValidator
from literature_pipeline.vault.manifest import ManifestStore
from literature_pipeline.vault.metadata_sync import MetadataSynchronizer
from literature_pipeline.vault.notes import initialize_notes_after_commit
from literature_pipeline.vault.paths import item_directory
from literature_pipeline.vault.transaction import TransactionManager
from literature_pipeline.zotero.attachments import (
    choose_default,
    discover_all_pdf_candidates,
    validate_selected_candidate,
)
from literature_pipeline.zotero.repository import ZoteroRepository


def _invalid_settings(message: str) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.INVALID_REQUEST,
            message=message,
            suggestion="Configure Zotero database and data paths before converting.",
            retryable=False,
        )
    )


class VaultItemPaths:
    def item_dir(self, vault: Path, item_key: str) -> Path:
        return item_directory(vault, item_key)


class ActiveLockAssertions:
    def assert_owned(self, lock: LockIdentity, vault: Path) -> None:
        try:
            canonical = vault.resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise _invalid_settings("The configured output root is unavailable.") from exc
        if canonical != lock.vault.resolve(strict=True):
            raise PipelineError(
                ErrorProblem(
                    code=ErrorCode.LOCK_OWNERSHIP_MISMATCH,
                    message="Write lock belongs to a different Vault.",
                    suggestion="Acquire the write lock for the configured output root.",
                    retryable=False,
                )
            )
        TransactionManager()._verify_lock(lock)


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class ZoteroAttachmentResolver:
    def __init__(self, repository: ZoteroRepository, storage_root: Path) -> None:
        self._repository = repository
        self._storage_root = storage_root

    def resolve(self, item_key: str, attachment_key: str | None) -> ResolvedAttachment:
        candidates = discover_all_pdf_candidates(
            self._repository.list_pdf_attachments(item_key)
        )
        if attachment_key is None:
            selected = choose_default(candidates)
        else:
            selected = next(
                (row for row in candidates if row.attachment_key == attachment_key), None
            )
        if selected is None:
            raise PipelineError(
                ErrorProblem(
                    code=ErrorCode.MISSING_PDF_ATTACHMENT,
                    message="No stored PDF attachment is available.",
                    suggestion="Attach a stored PDF in Zotero and retry.",
                    retryable=False,
                )
            )
        return validate_selected_candidate(
            self._storage_root,
            selected,
            selection_candidates=candidates,
            explicit_override=attachment_key is not None,
            expected_parent_item_key=item_key,
        )


@dataclass
class ConversionContainer:
    settings: Settings
    repository: ZoteroRepository
    attachments: ZoteroAttachmentResolver
    converter: MarkerAdapter
    normalizer: MarkerMarkdownNormalizer
    orchestrator: ConversionOrchestrator
    marker_options: dict[str, object]
    startup_warnings: tuple[WarningProblem, ...]

    def convert_one(
        self,
        item_key: ZoteroKey,
        lock: LockIdentity,
        workdir: Path,
        *,
        attachment_key: ZoteroKey | None = None,
        force: bool = False,
    ) -> ItemOutcome:
        request = ConvertRequest(
            item_key=item_key,
            vault=self.settings.output_root,
            attachment_key=attachment_key,
            force=force,
        )
        return self.orchestrator.convert_one(request, lock, workdir)

    def refresh_metadata(
        self,
        item_key: ZoteroKey,
        lock: LockIdentity,
        *,
        attachment_key: ZoteroKey | None = None,
    ) -> ItemOutcome:
        request = RefreshRequest(
            item_key=item_key,
            vault=self.settings.output_root,
            attachment_key=attachment_key,
        )
        return self.orchestrator.refresh_metadata(request, lock)

    def close(self) -> None:
        self.repository.close()


def build_conversion_container(
    settings: Settings,
    *,
    state_root: Path | None = None,
) -> ConversionContainer:
    if settings.zotero_db is None:
        raise _invalid_settings("Zotero database is not configured.")
    if settings.zotero_data_dir is None:
        raise _invalid_settings("Zotero data directory is not configured.")
    marker_options = json.loads(settings.marker_options_json)
    if not isinstance(marker_options, dict):
        raise _invalid_settings("Marker options are invalid.")
    typed_options: dict[str, object] = dict(marker_options)
    policy = (
        ExternalImagePolicy.ALLOW_WITH_WARNING
        if settings.allow_external_images
        else ExternalImagePolicy.REJECT
    )
    startup_warnings = configure_logging(settings)
    repository = ZoteroRepository(settings.zotero_db)
    attachments = ZoteroAttachmentResolver(
        repository, settings.zotero_data_dir / "storage"
    )
    cache_root = state_root or Path(platformdirs.user_state_path("literature-pipeline"))
    converter = MarkerAdapter(
        typed_options,
        MarkerRuntimeInspector(),
        ModelFingerprintCache(cache_root / "model-fingerprints"),
        external_image_policy=policy,
    )
    normalizer = MarkerMarkdownNormalizer(policy)
    transactions = TransactionManager()
    orchestrator = ConversionOrchestrator(
        locks=ActiveLockAssertions(),
        paths=VaultItemPaths(),
        transactions=transactions,
        attachments=attachments,
        repository=repository,
        converter=converter,
        manifests=ManifestStore(),
        output_builder=OutputBuilder(normalizer),
        metadata_sync=MetadataSynchronizer(),
        exporter=VaultExporter(),
        generated_validator=GeneratedOutputValidator(),
        clock=SystemClock(),
        notes_initializer=initialize_notes_after_commit,
        startup_warnings=startup_warnings,
    )
    return ConversionContainer(
        settings=settings,
        repository=repository,
        attachments=attachments,
        converter=converter,
        normalizer=normalizer,
        orchestrator=orchestrator,
        marker_options=typed_options,
        startup_warnings=startup_warnings,
    )
