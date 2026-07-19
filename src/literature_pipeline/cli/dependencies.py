from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import platformdirs
from pydantic import TypeAdapter, ValidationError

from literature_pipeline.config import Settings
from literature_pipeline.conversion.markdown import MarkerMarkdownNormalizer
from literature_pipeline.conversion.marker_adapter import MarkerAdapter, MarkerRuntimeInspector
from literature_pipeline.conversion.model_fingerprint import ModelFingerprintCache
from literature_pipeline.conversion.orchestrator import ConversionOrchestrator, ItemOutcome
from literature_pipeline.conversion.output_builder import OutputBuilder
from literature_pipeline.conversion.source_snapshot import snapshot_source_pdf
from literature_pipeline.conversion.temp_workdir import TempWorkdir
from literature_pipeline.diagnostics.cleaner import Cleaner
from literature_pipeline.diagnostics.doctor import Doctor
from literature_pipeline.diagnostics.verifier import RepairDecision, VerificationResult, Verifier
from literature_pipeline.domain.contracts import (
    ConvertRequest,
    LockIdentity,
    RefreshRequest,
    TempWorkdirKind,
)
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError, WarningProblem
from literature_pipeline.domain.models import (
    ExternalImagePolicy,
    ResolvedAttachment,
    SelectedAttachment,
    SourceSnapshot,
    ZoteroKey,
)
from literature_pipeline.locking.write_lock import SimpleWriteLock
from literature_pipeline.logging_config import configure_logging
from literature_pipeline.protocol.events import CleanTempDetails, CleanTempSummary
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.exporter import VaultExporter
from literature_pipeline.vault.frontmatter import metadata_fingerprint, split_article
from literature_pipeline.vault.generated_validator import GeneratedOutputValidator
from literature_pipeline.vault.manifest import (
    LegacyManifestV0,
    Manifest,
    ManifestStore,
)
from literature_pipeline.vault.metadata_sync import MetadataSynchronizer
from literature_pipeline.vault.notes import (
    initialize_notes_after_commit,
    initialize_notes_explicitly,
)
from literature_pipeline.vault.paths import item_directory
from literature_pipeline.vault.transaction import TransactionManager
from literature_pipeline.zotero.attachments import (
    choose_default,
    discover_all_pdf_candidates,
    validate_selected_candidate,
)
from literature_pipeline.zotero.repository import ZoteroRepository

_ZOTERO_KEY = TypeAdapter(ZoteroKey)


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
    cache_root = state_root or _state_root(settings)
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


def _validation_summary(exc: ValidationError) -> str:
    fields: list[str] = []
    for error in exc.errors(include_input=False, include_url=False):
        location = ".".join(str(part) for part in error["loc"]) or "settings"
        fields.append(f"{location}: {error['msg']}")
    return "Invalid settings: " + "; ".join(fields)


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        raise _invalid_settings(_validation_summary(exc)) from exc


def build_repository() -> ZoteroRepository:
    settings = load_settings()
    if settings.zotero_db is None:
        raise _invalid_settings("Zotero database is not configured.")
    return ZoteroRepository(settings.zotero_db)


def build_container() -> ConversionContainer:
    return build_conversion_container(load_settings())


def bind_container_vault(container: object, vault: Path) -> None:
    if isinstance(container, ConversionContainer):
        container.settings = container.settings.model_copy(update={"output_root": vault})


def _state_root(settings: Settings | None = None) -> Path:
    configured = settings or load_settings()
    return configured.state_root or Path(
        platformdirs.user_state_path("literature-pipeline")
    )


def build_lock(settings: Settings | None = None) -> SimpleWriteLock:
    return SimpleWriteLock(_state_root(settings))


def create_marker_workdir(
    run_id: str,
    lock: LockIdentity,
    settings: Settings | None = None,
) -> TempWorkdir:
    configured = settings or load_settings()
    return TempWorkdir.create(
        run_id,
        lock,
        TempWorkdirKind.MARKER_WORKDIR,
        temp_root=configured.temp_root,
    )


class _DoctorMarker:
    def __init__(
        self,
        adapter_factory: Callable[[], MarkerAdapter],
        cache_inspector: MarkerRuntimeInspector,
    ) -> None:
        self._adapter_factory = adapter_factory
        self._cache_inspector = cache_inspector
        self._adapter: MarkerAdapter | None = None

    def _get_adapter(self) -> MarkerAdapter:
        if self._adapter is None:
            self._adapter = self._adapter_factory()
        return self._adapter

    def models_present(self) -> bool:
        return self._cache_inspector.cached_model_roots() is not None

    def download(self) -> None:
        self._get_adapter().runtime_descriptor()
        if not self.models_present():
            raise RuntimeError("Marker download did not populate every required cache root")

    def load(self, *, force_rehash: bool, workdir: Path) -> None:
        if not workdir.is_dir():
            raise ValueError("diagnostic workdir is unavailable")
        self._get_adapter().identity(force_rehash=force_rehash)


def _marker_adapter(settings: Settings) -> MarkerAdapter:
    options = json.loads(settings.marker_options_json)
    if not isinstance(options, dict):
        raise _invalid_settings("Marker options are invalid.")
    policy = (
        ExternalImagePolicy.ALLOW_WITH_WARNING
        if settings.allow_external_images
        else ExternalImagePolicy.REJECT
    )
    return MarkerAdapter(
        dict(options),
        MarkerRuntimeInspector(),
        ModelFingerprintCache(_state_root(settings) / "model-fingerprints"),
        external_image_policy=policy,
    )


def build_doctor() -> Doctor:
    settings = load_settings()
    return Doctor(
        marker=_DoctorMarker(
            lambda: _marker_adapter(settings),
            MarkerRuntimeInspector(),
        ),
        write_lock=build_lock(settings),
        settings=settings,
        log_dir=settings.log_root,
        temp_root=settings.temp_root,
    )


def initialize_notes(vault: Path, item_key: ZoteroKey, lock: LockIdentity) -> ItemOutcome:
    result = initialize_notes_explicitly(item_directory(vault, item_key), item_key, lock)
    return ItemOutcome(kind="succeeded", item_key=item_key, warnings=result.warnings)


def list_vault_item_keys(vault: Path) -> tuple[ZoteroKey, ...]:
    items_root = vault / "_items"
    if not items_root.is_dir():
        return ()
    keys: list[ZoteroKey] = []
    for path in sorted(items_root.iterdir(), key=lambda value: value.name):
        if not path.is_dir():
            continue
        try:
            keys.append(_ZOTERO_KEY.validate_python(path.name))
        except ValidationError:
            continue
    return tuple(keys)


def _migration_error(message: str) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.MARKER_OUTPUT_INVALID,
            message=message,
            suggestion="Regenerate the item from its source PDF.",
            retryable=False,
        )
    )


class LegacyManifestCompatibility:
    def candidate(self, payload: bytes) -> Manifest | None:
        try:
            return LegacyManifestV0.model_validate_json(payload).migrate()
        except (UnicodeError, ValueError):
            return None

    def probe(self, payload: bytes) -> bool:
        return self.candidate(payload) is not None

    def validate_output(self, generated: Path, payload: bytes) -> bool:
        candidate = self.candidate(payload)
        if candidate is None:
            return False
        try:
            with ParentDirectoryHandle.open(generated) as root:
                root.verify_path(generated)
                article = root.read_bytes("article.md")
                with root.open_child("assets") as assets:
                    names = assets.list_names()
                    for name in names:
                        assets.read_bytes(name)
                root.verify_path(generated)
            parts = split_article(article)
            if hashlib.sha256(article).hexdigest() != candidate.outputs.article_sha256:
                return False
            if hashlib.sha256(parts.body).hexdigest() != candidate.outputs.body_sha256:
                return False
            if len(names) != candidate.outputs.asset_count:
                return False
            expected_frontmatter = {
                "zotero_item_key": candidate.item.item_key,
                "zotero_attachment_key": candidate.item.attachment_item_key,
                "source_sha256": candidate.source.sha256,
            }
            if any(
                parts.frontmatter.get(name) != value
                for name, value in expected_frontmatter.items()
            ):
                return False
            local, external, unsafe = GeneratedOutputValidator._references(
                parts.body.decode("utf-8")
            )
            if unsafe or (
                external and candidate.converter.external_image_policy == "reject"
            ):
                return False
            return all(reference.removeprefix("assets/") in names for reference in local)
        except (OSError, RuntimeError, UnicodeError, ValueError, PipelineError):
            return False

    def migrate(self, item_dir: Path, lock: LockIdentity) -> None:
        ActiveLockAssertions().assert_owned(lock, lock.vault)
        expected = item_directory(lock.vault, item_dir.name)
        if expected != item_dir.absolute():
            raise _migration_error("Legacy manifest item does not belong to the write lock.")
        generated = item_dir / "generated"
        with ParentDirectoryHandle.open(generated) as handle:
            payload = handle.read_bytes("manifest.json")
        candidate = self.candidate(payload)
        if candidate is None or not self.validate_output(generated, payload):
            raise _migration_error("Legacy manifest is unsupported or output validation failed.")
        canonical = ManifestStore().serialize(candidate)

        def revalidate_payload() -> None:
            with ParentDirectoryHandle.open(generated) as current:
                if current.read_bytes("manifest.json") != payload:
                    raise _migration_error("Legacy manifest changed during migration.")

        with ParentDirectoryHandle.open(generated) as handle:
            handle.atomic_replace_bytes(
                "manifest.json",
                canonical,
                replace=True,
                pre_publish=revalidate_payload,
            )


class ProductionVerificationCallbacks:
    def __init__(
        self,
        *,
        container: ConversionContainer,
        compatibility: LegacyManifestCompatibility | None = None,
        snapshotter: Callable[[Path, SelectedAttachment], SourceSnapshot] = snapshot_source_pdf,
    ) -> None:
        self._container = container
        self.compatibility = compatibility or LegacyManifestCompatibility()
        self._snapshotter = snapshotter

    @staticmethod
    def _require_item_key(item_dir: Path, manifest: Manifest) -> ZoteroKey:
        key = _ZOTERO_KEY.validate_python(item_dir.name)
        if manifest.item.item_key != key:
            raise _migration_error("Manifest item key differs from its item directory.")
        return key

    def _strict_manifest(self, item_dir: Path) -> Manifest:
        manifest = ManifestStore().load(item_dir / "generated")
        self._require_item_key(item_dir, manifest)
        return manifest

    def _source_manifest(self, item_dir: Path) -> Manifest:
        try:
            return self._strict_manifest(item_dir)
        except PipelineError as exc:
            payload = (item_dir / "generated" / "manifest.json").read_bytes()
            candidate = self.compatibility.candidate(payload)
            if candidate is None:
                raise _migration_error(
                    "Manifest is not a supported source identity."
                ) from exc
            self._require_item_key(item_dir, candidate)
            return candidate

    def metadata_current(self, item_dir: Path, manifest: Manifest) -> bool:
        try:
            strict = self._strict_manifest(item_dir)
            if strict != manifest:
                return False
            metadata = self._container.repository.get_item(strict.item.item_key)
            return metadata_fingerprint(metadata) == strict.metadata.fingerprint
        except (OSError, RuntimeError, ValueError, PipelineError):
            return False

    def recorded_attachment_key(self, item_dir: Path) -> ZoteroKey:
        return self._source_manifest(item_dir).item.attachment_item_key

    def _resolved_source(
        self, item_dir: Path
    ) -> tuple[Manifest, ResolvedAttachment, SourceSnapshot]:
        manifest = self._source_manifest(item_dir)
        resolved = self._container.attachments.resolve(
            manifest.item.item_key, manifest.item.attachment_item_key
        )
        attachment = resolved.attachment
        snapshot = self._snapshotter(attachment.source_path, attachment)
        return manifest, resolved, snapshot

    def source_available(self, item_dir: Path) -> bool:
        try:
            self._resolved_source(item_dir)
        except (OSError, RuntimeError, ValueError, PipelineError):
            return False
        return True

    def source_matches(self, item_dir: Path, manifest: Manifest) -> bool:
        try:
            strict, resolved, snapshot = self._resolved_source(item_dir)
            return (
                strict == manifest
                and resolved.attachment.attachment_key
                == manifest.item.attachment_item_key
                and snapshot == manifest.source
            )
        except (OSError, RuntimeError, ValueError, PipelineError):
            return False


class VerificationRepairService:
    def __init__(
        self,
        *,
        vault: Path,
        lock: LockIdentity,
        run_id: str,
        container: ConversionContainer,
        workdir_factory: Callable[[], TempWorkdir],
        manifest_migrator: Callable[[Path, LockIdentity], None],
        verifier_factory: Callable[..., Verifier] = Verifier,
        callbacks: ProductionVerificationCallbacks | None = None,
    ) -> None:
        self._vault = vault
        self._lock = lock
        self._run_id = run_id
        self._container = container
        self._workdir_factory = workdir_factory
        self._manifest_migrator = manifest_migrator
        self._verifier_factory = verifier_factory
        self._callbacks = callbacks
        self._workdir: TempWorkdir | None = None
        self._attachment_keys: dict[Path, ZoteroKey] = {}

    @staticmethod
    def _item_key(item_dir: Path) -> ZoteroKey:
        return _ZOTERO_KEY.validate_python(item_dir.name)

    def source_available(self, item_dir: Path) -> bool:
        if self._callbacks is not None:
            return self._callbacks.source_available(item_dir)
        try:
            self._container.attachments.resolve(self._item_key(item_dir), None)
        except (OSError, RuntimeError, ValueError, PipelineError):
            return False
        return True

    def _recorded_attachment_key(self, item_dir: Path) -> ZoteroKey | None:
        if self._callbacks is None:
            return None
        if item_dir not in self._attachment_keys:
            self._attachment_keys[item_dir] = self._callbacks.recorded_attachment_key(
                item_dir
            )
        return self._attachment_keys[item_dir]

    def repair(
        self, decision: RepairDecision, item_dir: Path, lock: LockIdentity
    ) -> None:
        if lock != self._lock:
            raise RuntimeError("verification repair lock identity changed")
        item_key = self._item_key(item_dir)
        attachment_key = self._recorded_attachment_key(item_dir)
        if decision is RepairDecision.MIGRATE_MANIFEST:
            self._manifest_migrator(item_dir, lock)
            return
        if decision is RepairDecision.METADATA_REFRESH:
            if attachment_key is None:
                self._container.refresh_metadata(item_key, lock)
            else:
                self._container.refresh_metadata(
                    item_key, lock, attachment_key=attachment_key
                )
            return
        if decision is RepairDecision.FULL_CONVERSION:
            if self._workdir is None:
                self._workdir = self._workdir_factory()
            marker_dir = self._workdir.item_marker_dir(item_key)
            if attachment_key is None:
                self._container.convert_one(item_key, lock, marker_dir, force=True)
            else:
                self._container.convert_one(
                    item_key,
                    lock,
                    marker_dir,
                    attachment_key=attachment_key,
                    force=True,
                )
            return
        raise RuntimeError(f"unsupported external repair decision: {decision}")

    def verify(self, item_key: ZoteroKey) -> VerificationResult:
        options: dict[str, object] = {
            "source_available": self.source_available,
            "repair": self.repair,
        }
        if self._callbacks is not None:
            options.update(
                metadata_current=self._callbacks.metadata_current,
                source_matches=self._callbacks.source_matches,
                migration_probe=self._callbacks.compatibility.probe,
                legacy_output_valid=self._callbacks.compatibility.validate_output,
            )
        verifier = self._verifier_factory(
            **options,
        )
        return verifier.verify_with_lock(item_directory(self._vault, item_key), self._lock)

    def cleanup(self) -> bool:
        cleaned = True
        try:
            self._container.close()
        except Exception:
            logging.getLogger("literature_pipeline").exception(
                "Verification container cleanup failed."
            )
            cleaned = False
        if self._workdir is not None:
            try:
                cleaned = self._workdir.cleanup() and cleaned
            except Exception:
                logging.getLogger("literature_pipeline").exception(
                    "Verification work directory cleanup is pending."
                )
                cleaned = False
        return cleaned


def migrate_manifest(item_dir: Path, lock: LockIdentity) -> None:
    LegacyManifestCompatibility().migrate(item_dir, lock)


def build_verification_repair_service(
    vault: Path, lock: LockIdentity, run_id: str
) -> VerificationRepairService:
    container = build_container()
    bind_container_vault(container, vault)
    compatibility = LegacyManifestCompatibility()
    callbacks = ProductionVerificationCallbacks(
        container=container,
        compatibility=compatibility,
    )
    return VerificationRepairService(
        vault=vault,
        lock=lock,
        run_id=run_id,
        container=container,
        workdir_factory=lambda: create_marker_workdir(run_id, lock),
        manifest_migrator=compatibility.migrate,
        callbacks=callbacks,
    )


def verify_item(
    vault: Path,
    item_key: ZoteroKey,
    *,
    repair: bool,
    lock: LockIdentity | None,
) -> ItemOutcome:
    service: VerificationRepairService | None = None
    if repair:
        if lock is None:
            raise _invalid_settings("Verify repair requires the command write lock.")
        service = build_verification_repair_service(vault, lock, lock.run_id)
        try:
            result = service.verify(item_key)
        finally:
            service.cleanup()
    else:
        container = build_container()
        bind_container_vault(container, vault)
        callbacks = ProductionVerificationCallbacks(container=container)
        try:
            result = Verifier(
                metadata_current=callbacks.metadata_current,
                source_matches=callbacks.source_matches,
                migration_probe=callbacks.compatibility.probe,
                legacy_output_valid=callbacks.compatibility.validate_output,
            ).verify(item_directory(vault, item_key), repair=False)
        finally:
            container.close()
    if result.error is not None:
        raise PipelineError(result.error)
    return ItemOutcome(kind="succeeded", item_key=item_key, warnings=result.warnings)


def clean_temp(
    vault: Path, lock: LockIdentity
) -> tuple[CleanTempSummary, CleanTempDetails]:
    settings = load_settings()
    cleaner = Cleaner(transactions=TransactionManager())
    temp_result = cleaner.clean_temp_roots(settings.temp_root)
    vault_result = cleaner.clean_transaction_residues(vault, lock)
    return Cleaner._merge(temp_result, vault_result)
