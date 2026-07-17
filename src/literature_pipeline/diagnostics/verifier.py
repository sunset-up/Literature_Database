from __future__ import annotations

import hashlib
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.contracts import (
    LockIdentity,
    RecoveryAction,
    RecoveryInspection,
    RecoveryResult,
    ReleaseResult,
    ValidationResult,
)
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError, WarningProblem
from literature_pipeline.vault.frontmatter import split_article
from literature_pipeline.vault.generated_validator import GeneratedOutputValidator
from literature_pipeline.vault.manifest import Manifest, ManifestStore
from literature_pipeline.vault.transaction import Journal, TransactionManager


class RepairDecision(StrEnum):
    REPORT_ONLY = "report_only"
    MIGRATE_MANIFEST = "migrate_manifest"
    METADATA_REFRESH = "metadata_refresh"
    FULL_CONVERSION = "full_conversion"
    DETERMINISTIC_RECOVERY = "deterministic_recovery"


class VerificationSnapshot(StrictModel):
    manifest_valid: bool
    article_hash_matches: bool
    body_hash_matches: bool
    resources_valid: bool
    metadata_current: bool
    manifest_migration_required: bool
    transaction_certain: bool
    multiple_backups: bool
    source_matches: bool = True
    recovery_required: bool = False
    warnings: tuple[WarningProblem, ...] = ()


class VerificationResult(StrictModel):
    valid: bool
    decision: RepairDecision
    error: ErrorProblem | None = None
    warnings: tuple[WarningProblem, ...] = ()


class RepairLockPort(Protocol):
    def acquire(self, vault: Path, run_id: str, command: str) -> LockIdentity: ...

    def release(self, expected: LockIdentity) -> ReleaseResult: ...


class VerificationTransactionPort(Protocol):
    def inspect_recovery(
        self, item_dir: Path, lock: LockIdentity
    ) -> RecoveryInspection: ...

    def apply_recovery(
        self, inspection: RecoveryInspection, source: None, lock: LockIdentity
    ) -> RecoveryResult: ...

    def inspect_recovery_readonly(
        self, item_dir: Path, vault: Path
    ) -> RecoveryInspection: ...


class ManifestPort(Protocol):
    def load(self, generated_dir: Path) -> Manifest: ...


class GeneratedValidatorPort(Protocol):
    def validate(self, generated_dir: Path, manifest: Manifest) -> ValidationResult: ...


Inspector = Callable[[Path], VerificationSnapshot]
RepairExecutor = Callable[[RepairDecision, Path, LockIdentity], None]


def _problem(code: ErrorCode, message: str, suggestion: str) -> ErrorProblem:
    return ErrorProblem(code=code, message=message, suggestion=suggestion, retryable=False)


class Verifier:
    def __init__(
        self,
        *,
        inspector: Inspector | None = None,
        source_available: Callable[[Path], bool] | None = None,
        repair: RepairExecutor | None = None,
        write_lock: RepairLockPort | None = None,
        run_id: Callable[[], str] | None = None,
        transactions: VerificationTransactionPort | None = None,
        metadata_current: Callable[[Path, Manifest], bool] | None = None,
        source_matches: Callable[[Path, Manifest], bool] | None = None,
        migration_probe: Callable[[bytes], bool] | None = None,
        legacy_output_valid: Callable[[Path, bytes], bool] | None = None,
        manifests: ManifestPort | None = None,
        generated_validator: GeneratedValidatorPort | None = None,
    ) -> None:
        self._inspector = inspector
        self.source_available = source_available or (lambda _path: False)
        self._repair = repair
        self._write_lock = write_lock
        self._run_id = run_id or (lambda: "verify-repair")
        self._transactions = transactions or TransactionManager()
        self._metadata_current = metadata_current or (lambda _path, _manifest: True)
        self._source_matches = source_matches or (lambda _path, _manifest: True)
        self._migration_probe = migration_probe or (lambda _payload: False)
        self._legacy_output_valid = legacy_output_valid or (
            lambda _generated, _payload: False
        )
        self._manifests = manifests or ManifestStore()
        self._generated_validator = generated_validator or GeneratedOutputValidator()

    def verify(self, item_dir: Path, *, repair: bool = False) -> VerificationResult:
        if not repair:
            snapshot = self._inspect(item_dir, None)
            return self._reported(snapshot)

        lock_service = self._write_lock
        if lock_service is None:
            raise PipelineError(
                _problem(
                    ErrorCode.LOCK_ACQUISITION_FAILED,
                    "Verify repair requires a Vault write lock.",
                    "Configure the application-state write lock and retry.",
                )
            )
        vault = self._vault_for(item_dir)
        lock = lock_service.acquire(vault, self._run_id(), "verify --repair")
        try:
            snapshot = self._inspect(item_dir, lock)
            decision, error = self._repair_decision(item_dir, snapshot)
            if error is not None or decision is RepairDecision.REPORT_ONLY:
                result = VerificationResult(
                    valid=False if error is not None else self._snapshot_valid(snapshot),
                    decision=RepairDecision.REPORT_ONLY,
                    error=error,
                    warnings=snapshot.warnings,
                )
            else:
                repair_warnings = self._execute_repair(decision, item_dir, lock)
                warnings = snapshot.warnings + repair_warnings
                if decision is RepairDecision.DETERMINISTIC_RECOVERY:
                    result = self._after_recovery(item_dir, lock, warnings)
                else:
                    result = VerificationResult(
                        valid=True,
                        decision=decision,
                        warnings=warnings,
                    )
        finally:
            release = lock_service.release(lock)
            if not release.released:
                assert release.error is not None
                raise PipelineError(release.error)
        return result

    def _inspect(
        self, item_dir: Path, lock: LockIdentity | None
    ) -> VerificationSnapshot:
        if self._inspector is not None:
            return self._inspector(item_dir)
        return self._inspect_generated(item_dir, lock)

    def _execute_repair(
        self, decision: RepairDecision, item_dir: Path, lock: LockIdentity
    ) -> tuple[WarningProblem, ...]:
        if decision is RepairDecision.DETERMINISTIC_RECOVERY:
            inspection = self._transactions.inspect_recovery(item_dir, lock)
            if inspection.requires_source_check:
                raise PipelineError(
                    _problem(
                        ErrorCode.SOURCE_UNAVAILABLE_FOR_REPAIR,
                        "Transaction recovery requires the source PDF.",
                        "Restore the source PDF and retry repair.",
                    )
                )
            result = self._transactions.apply_recovery(inspection, None, lock)
            if result.action is RecoveryAction.MANUAL_RECOVERY:
                raise PipelineError(
                    _problem(
                        ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                        "Transaction recovery is not deterministic.",
                        "Retain all transaction evidence for manual inspection.",
                    )
                )
            return result.warnings
        if self._repair is None:
            raise PipelineError(
                _problem(
                    ErrorCode.INTERNAL_ERROR,
                    "The selected repair service is unavailable.",
                    "Configure the conversion repair services and retry.",
                )
            )
        self._repair(decision, item_dir, lock)
        return ()

    def _after_recovery(
        self,
        item_dir: Path,
        lock: LockIdentity,
        warnings: tuple[WarningProblem, ...],
    ) -> VerificationResult:
        snapshot = self._inspect(item_dir, lock)
        decision, error = self._repair_decision(item_dir, snapshot)
        merged = warnings + snapshot.warnings
        if error is not None:
            return VerificationResult(
                valid=False,
                decision=RepairDecision.REPORT_ONLY,
                error=error,
                warnings=merged,
            )
        if decision is RepairDecision.DETERMINISTIC_RECOVERY:
            return VerificationResult(
                valid=False,
                decision=RepairDecision.REPORT_ONLY,
                error=_problem(
                    ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                    "Transaction recovery remains incomplete.",
                    "Retain the transaction evidence and inspect it manually.",
                ),
                warnings=merged,
            )
        if decision is RepairDecision.REPORT_ONLY:
            valid = self._snapshot_valid(snapshot)
            return VerificationResult(
                valid=valid,
                decision=RepairDecision.REPORT_ONLY,
                error=(
                    None
                    if valid
                    else _problem(
                        ErrorCode.COMPLETED_OUTPUT_INVALID,
                        "Generated output remains invalid after recovery.",
                        "Restore the source PDF and run a full conversion.",
                    )
                ),
                warnings=merged,
            )
        followup_warnings = self._execute_repair(decision, item_dir, lock)
        return VerificationResult(
            valid=True,
            decision=decision,
            warnings=merged + followup_warnings,
        )

    def _repair_decision(
        self, item_dir: Path, snapshot: VerificationSnapshot
    ) -> tuple[RepairDecision, ErrorProblem | None]:
        decision, error = self._classify(snapshot)
        if decision in {
            RepairDecision.METADATA_REFRESH,
            RepairDecision.FULL_CONVERSION,
        } and not self.source_available(item_dir):
            return RepairDecision.REPORT_ONLY, _problem(
                ErrorCode.SOURCE_UNAVAILABLE_FOR_REPAIR,
                "The source PDF is unavailable for repair.",
                "Restore the original Zotero stored PDF before repairing generated output.",
            )
        return decision, error

    @staticmethod
    def _classify(
        snapshot: VerificationSnapshot,
    ) -> tuple[RepairDecision, ErrorProblem | None]:
        if not snapshot.transaction_certain or snapshot.multiple_backups:
            return RepairDecision.REPORT_ONLY, _problem(
                ErrorCode.TRANSACTION_RECOVERY_REQUIRED,
                "Transaction state is not deterministic.",
                "Retain all transaction evidence for manual inspection.",
            )
        if snapshot.recovery_required:
            return RepairDecision.DETERMINISTIC_RECOVERY, None
        if (
            snapshot.manifest_migration_required
            and snapshot.article_hash_matches
            and snapshot.body_hash_matches
            and snapshot.resources_valid
        ):
            return RepairDecision.MIGRATE_MANIFEST, None
        if snapshot.body_hash_matches and (
            not snapshot.article_hash_matches or not snapshot.metadata_current
        ):
            return RepairDecision.METADATA_REFRESH, None
        if not (
            snapshot.manifest_valid
            and snapshot.source_matches
            and snapshot.article_hash_matches
            and snapshot.body_hash_matches
            and snapshot.resources_valid
        ):
            return RepairDecision.FULL_CONVERSION, None
        return RepairDecision.REPORT_ONLY, None

    @classmethod
    def _reported(cls, snapshot: VerificationSnapshot) -> VerificationResult:
        valid = cls._snapshot_valid(snapshot)
        error = None
        if not valid:
            error = _problem(
                ErrorCode.COMPLETED_OUTPUT_INVALID,
                "Generated output did not pass verification.",
                "Run verify --repair only when the source PDF is available.",
            )
        return VerificationResult(
            valid=valid,
            decision=RepairDecision.REPORT_ONLY,
            error=error,
            warnings=snapshot.warnings,
        )

    @staticmethod
    def _snapshot_valid(snapshot: VerificationSnapshot) -> bool:
        return (
            snapshot.manifest_valid
            and snapshot.source_matches
            and snapshot.article_hash_matches
            and snapshot.body_hash_matches
            and snapshot.resources_valid
            and snapshot.metadata_current
            and snapshot.transaction_certain
            and not snapshot.multiple_backups
            and not snapshot.manifest_migration_required
            and not snapshot.recovery_required
        )

    @staticmethod
    def _vault_for(item_dir: Path) -> Path:
        if item_dir.parent.name == "_items":
            return item_dir.parent.parent
        return item_dir.parent

    def _inspect_generated(
        self, item_dir: Path, lock: LockIdentity | None
    ) -> VerificationSnapshot:
        generated = item_dir / "generated" if item_dir.name != "generated" else item_dir
        backups = tuple(item_dir.glob(".backup-*"))
        journal = item_dir / ".transaction.json"
        transaction_certain = True
        recovery_required = False
        if journal.exists():
            try:
                Journal.model_validate_json(journal.read_bytes())
                if lock is not None:
                    inspection = self._transactions.inspect_recovery(item_dir, lock)
                else:
                    inspection = self._transactions.inspect_recovery_readonly(
                        item_dir, self._vault_for(item_dir)
                    )
                recovery_required = inspection.safe_action not in {
                    None,
                    RecoveryAction.NO_ACTION,
                }
                if inspection.safe_action is RecoveryAction.MANUAL_RECOVERY:
                    transaction_certain = False
            except (OSError, UnicodeError, ValueError, PipelineError):
                transaction_certain = False
        try:
            manifest = self._manifests.load(generated)
            article = (generated / "article.md").read_bytes()
            parts = split_article(article)
            validation = self._generated_validator.validate(generated, manifest)
            outputs = manifest.outputs
            return VerificationSnapshot(
                manifest_valid=True,
                article_hash_matches=hashlib.sha256(article).hexdigest()
                == outputs.article_sha256,
                body_hash_matches=hashlib.sha256(parts.body).hexdigest()
                == outputs.body_sha256,
                resources_valid=validation.valid,
                metadata_current=self._metadata_current(item_dir, manifest),
                manifest_migration_required=False,
                transaction_certain=transaction_certain,
                multiple_backups=len(backups) > 1,
                source_matches=self._source_matches(item_dir, manifest),
                recovery_required=recovery_required,
                warnings=validation.warnings,
            )
        except (OSError, RuntimeError, UnicodeError, ValueError, PipelineError):
            try:
                manifest_payload = (generated / "manifest.json").read_bytes()
                migration_required = self._migration_probe(manifest_payload)
                legacy_valid = migration_required and self._legacy_output_valid(
                    generated, manifest_payload
                )
            except (OSError, RuntimeError, ValueError):
                migration_required = False
                legacy_valid = False
            return VerificationSnapshot(
                manifest_valid=legacy_valid,
                article_hash_matches=legacy_valid,
                body_hash_matches=legacy_valid,
                resources_valid=legacy_valid,
                metadata_current=False,
                manifest_migration_required=migration_required,
                transaction_certain=transaction_certain,
                multiple_backups=len(backups) > 1,
                source_matches=legacy_valid,
                recovery_required=recovery_required,
            )
