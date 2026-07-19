from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import sqlite3
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Protocol

import platformdirs

from literature_pipeline.config import Settings
from literature_pipeline.conversion.temp_workdir import TempWorkdir
from literature_pipeline.domain.contracts import (
    LockInspection,
    LockProcessState,
    StaleLockClearResult,
    StaleLockStatus,
    TempWorkdirKind,
)
from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningProblem,
)
from literature_pipeline.logging_config import configure_logging
from literature_pipeline.protocol.queries import DoctorCheck, DoctorResponse
from literature_pipeline.vault.paths import validate_output_root
from literature_pipeline.zotero.schema import ZoteroSchemaMapper


class MarkerDoctorPort(Protocol):
    def models_present(self) -> bool: ...

    def download(self) -> None: ...

    def load(self, *, force_rehash: bool, workdir: Path) -> None: ...


class StaleLockPort(Protocol):
    def clear_stale(self, vault: Path) -> StaleLockClearResult: ...

    def inspect(self, vault: Path) -> LockInspection: ...


BasicCheck = Callable[[], ErrorCode | DoctorCheck | bool | None]
LoggingInitializer = Callable[[Settings], tuple[WarningProblem, ...]]


def _invalid_request(message: str) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.INVALID_REQUEST,
            message=message,
            suggestion="Use --full for model loading, downloads, and model rehashing.",
            retryable=False,
        )
    )


def _check(
    name: str,
    *,
    ok: bool,
    code: ErrorCode | None = None,
    message: str | None = None,
    suggestion: str | None = None,
) -> DoctorCheck:
    return DoctorCheck(
        name=name,
        ok=ok,
        code=code,
        message=message or ("Check passed." if ok else "Check failed."),
        suggestion=suggestion,
    )


class Doctor:
    def __init__(
        self,
        *,
        marker: MarkerDoctorPort,
        write_lock: StaleLockPort,
        basic_checks: Mapping[str, BasicCheck] | None = None,
        settings: Settings | None = None,
        log_dir: Path | None = None,
        temp_root: Path | None = None,
        run_id: Callable[[], str] | None = None,
        logging_initializer: LoggingInitializer | None = None,
    ) -> None:
        self._marker = marker
        self._write_lock = write_lock
        self._basic_checks = dict(basic_checks) if basic_checks is not None else None
        self._settings = settings or Settings()
        self._log_dir = log_dir or Path(platformdirs.user_log_path("literature-pipeline"))
        self._temp_root = temp_root
        self._run_id = run_id or (lambda: "doctor-full")
        self._logging_initializer = logging_initializer or configure_logging

    def run(
        self,
        *,
        vault: Path | None = None,
        full: bool = False,
        allow_model_download: bool = False,
        rehash_models: bool = False,
        clear_stale_lock: bool = False,
    ) -> DoctorResponse:
        if rehash_models and not full:
            raise _invalid_request("Model rehashing requires full doctor mode.")
        if allow_model_download and not full:
            raise _invalid_request("Model download authorization requires full doctor mode.")
        if clear_stale_lock and vault is None:
            raise _invalid_request("Clearing a stale lock requires a Vault path.")

        effective_vault = vault or self._settings.output_root
        callbacks = (
            self._basic_checks
            if self._basic_checks is not None
            else self._default_checks(effective_vault)
        )
        checks = [self._marker_import_check()]
        checks.extend(self._run_basic_check(name, callback) for name, callback in callbacks.items())
        checks.append(self._log_retention_check())
        if clear_stale_lock:
            assert vault is not None
            checks.append(self._clear_stale_lock(vault))
        if full:
            checks.append(self._full_marker_check(allow_model_download, rehash_models))
        return DoctorResponse(protocol_version=1, ok=all(row.ok for row in checks), checks=checks)

    def _default_checks(self, vault: Path) -> Mapping[str, BasicCheck]:
        return {
            "runtime": self._runtime_check,
            "zotero-sqlite": self._zotero_sqlite_check,
            "zotero-data-dir": self._zotero_data_dir_check,
            "vault": lambda: self._vault_check(vault),
            "disk-space": lambda: self._disk_check(vault),
            "write-lock": lambda: self._write_lock_check(vault),
            "transaction-residues": lambda: self._transaction_check(vault),
            "log-directory": self._log_directory_check,
        }

    @staticmethod
    def _runtime_check() -> bool:
        return bool(platform.system()) and sys.version_info[:2] == (3, 11)

    def _zotero_sqlite_check(self) -> ErrorCode | None:
        database = self._settings.zotero_db
        if database is None or not database.is_file():
            return ErrorCode.ZOTERO_DB_NOT_FOUND
        try:
            database_uri = database.resolve(strict=True).as_uri() + "?mode=ro"
            connection = sqlite3.connect(database_uri, uri=True)
            try:
                connection.row_factory = sqlite3.Row
                missing = ZoteroSchemaMapper().missing_requirements(connection)
            finally:
                connection.close()
        except (OSError, RuntimeError, sqlite3.Error, ValueError):
            return ErrorCode.ZOTERO_DB_UNREADABLE
        return ErrorCode.UNSUPPORTED_ZOTERO_SCHEMA if missing else None

    def _zotero_data_dir_check(self) -> ErrorCode | None:
        data_dir = self._settings.zotero_data_dir
        if data_dir is None or not data_dir.is_dir():
            return ErrorCode.ZOTERO_DB_UNREADABLE
        return None

    @staticmethod
    def _vault_check(vault: Path) -> ErrorCode | None:
        try:
            validate_output_root(vault)
        except PipelineError as exc:
            return exc.problem.code
        return None

    @staticmethod
    def _disk_check(vault: Path) -> ErrorCode | None:
        try:
            free = shutil.disk_usage(vault).free
        except OSError:
            return ErrorCode.VAULT_NOT_ACCESSIBLE
        return ErrorCode.INSUFFICIENT_DISK_SPACE if free < 100 * 1024 * 1024 else None

    def _write_lock_check(self, vault: Path) -> ErrorCode | None:
        inspection = self._write_lock.inspect(vault)
        if not inspection.exists:
            return None
        if not inspection.valid_metadata:
            return ErrorCode.LOCK_METADATA_INVALID
        return {
            LockProcessState.RUNNING: ErrorCode.WRITE_TASK_ALREADY_RUNNING,
            LockProcessState.STALE: ErrorCode.STALE_WRITE_LOCK_FOUND,
            LockProcessState.UNCERTAIN: ErrorCode.PROCESS_IDENTITY_UNAVAILABLE,
            LockProcessState.MISSING: None,
        }[inspection.process_state]

    @staticmethod
    def _transaction_check(vault: Path) -> ErrorCode | None:
        items = vault / "_items"
        if not items.is_dir():
            return None
        try:
            for item in items.iterdir():
                if not item.is_dir():
                    continue
                names = tuple(child.name for child in item.iterdir())
                if ".transaction.json" in names or any(
                    name.startswith((".staging-", ".backup-")) for name in names
                ):
                    return ErrorCode.TRANSACTION_RECOVERY_REQUIRED
        except OSError:
            return ErrorCode.TRANSACTION_JOURNAL_INVALID
        return None

    def _log_directory_check(self) -> ErrorCode | None:
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            if not os.access(self._log_dir, os.W_OK):
                return ErrorCode.INTERNAL_ERROR
        except OSError:
            return ErrorCode.INTERNAL_ERROR
        return None

    def _log_retention_check(self) -> DoctorCheck:
        warnings = self._logging_initializer(self._settings)
        if not warnings:
            return _check(
                "log-retention",
                ok=True,
                message="Application log retention cleanup completed.",
            )
        warning = warnings[0]
        return _check(
            "log-retention",
            ok=False,
            code=ErrorCode.INTERNAL_ERROR,
            message=f"{warning.code.value}: {warning.message}",
            suggestion=warning.suggestion,
        )

    @staticmethod
    def _marker_import_check() -> DoctorCheck:
        available = importlib.util.find_spec("marker") is not None
        return _check(
            "marker-import",
            ok=available,
            code=None if available else ErrorCode.MARKER_NOT_AVAILABLE,
            message="Marker is importable." if available else "Marker is not importable.",
            suggestion=None if available else "Install the pinned Marker dependency.",
        )

    @staticmethod
    def _run_basic_check(name: str, callback: BasicCheck) -> DoctorCheck:
        try:
            result = callback()
        except PipelineError as exc:
            return _check(
                name,
                ok=False,
                code=exc.problem.code,
                message=exc.problem.message,
                suggestion=exc.problem.suggestion,
            )
        except (OSError, RuntimeError, ValueError):
            return _check(
                name,
                ok=False,
                code=ErrorCode.INTERNAL_ERROR,
                message="The diagnostic check could not be completed.",
                suggestion="Inspect the redacted application log for details.",
            )
        if isinstance(result, DoctorCheck):
            return result
        if isinstance(result, ErrorCode):
            return _check(
                name,
                ok=False,
                code=result,
                suggestion="Correct this diagnostic failure and retry.",
            )
        return _check(name, ok=result is not False)

    def _full_marker_check(self, allow_download: bool, force_rehash: bool) -> DoctorCheck:
        try:
            present = self._marker.models_present()
            if not present and not allow_download:
                return _check(
                    "marker-models",
                    ok=False,
                    code=ErrorCode.MARKER_MODEL_DOWNLOAD_REQUIRED,
                    message="Marker model files are not available locally.",
                    suggestion="Authorize model download explicitly and retry full doctor mode.",
                )
            if not present:
                try:
                    self._marker.download()
                except (OSError, RuntimeError, ValueError):
                    return _check(
                        "marker-models",
                        ok=False,
                        code=ErrorCode.MARKER_MODEL_DOWNLOAD_FAILED,
                        message="Marker model download failed.",
                        suggestion="Check network access, cache permissions, and disk space.",
                    )
                if not self._marker.models_present():
                    return _check(
                        "marker-models",
                        ok=False,
                        code=ErrorCode.MARKER_MODEL_DOWNLOAD_FAILED,
                        message="Downloaded Marker models could not be verified.",
                        suggestion="Inspect the model cache and retry.",
                    )
            workdir = TempWorkdir.create(
                self._run_id(),
                None,
                TempWorkdirKind.DIAGNOSTIC_WORKDIR,
                self._temp_root,
            )
            try:
                self._marker.load(force_rehash=force_rehash, workdir=workdir.root)
            finally:
                workdir.cleanup()
            return _check("marker-models", ok=True, message="Marker models loaded successfully.")
        except PipelineError as exc:
            return _check(
                "marker-models",
                ok=False,
                code=exc.problem.code,
                message=exc.problem.message,
                suggestion=exc.problem.suggestion,
            )
        except (OSError, RuntimeError, ValueError):
            return _check(
                "marker-models",
                ok=False,
                code=ErrorCode.MARKER_MODEL_LOAD_FAILED,
                message="Marker models could not be loaded.",
                suggestion="Inspect the model cache and available memory.",
            )

    def _clear_stale_lock(self, vault: Path) -> DoctorCheck:
        result = self._write_lock.clear_stale(vault)
        if result.status in {StaleLockStatus.NO_LOCK, StaleLockStatus.STALE_LOCK_CLEARED}:
            return _check(
                "clear-stale-lock",
                ok=True,
                message=(
                    "No write lock exists."
                    if result.status is StaleLockStatus.NO_LOCK
                    else "The stale write lock was cleared."
                ),
            )
        assert isinstance(result.code, ErrorCode)
        return _check(
            "clear-stale-lock",
            ok=False,
            code=result.code,
            message="The write lock was retained because ownership was not safely stale.",
            suggestion="Do not remove the lock manually unless process ownership is confirmed.",
        )
