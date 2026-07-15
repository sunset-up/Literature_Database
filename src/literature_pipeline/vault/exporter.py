from __future__ import annotations

from literature_pipeline.conversion.output_builder import PreparedOutput
from literature_pipeline.domain.contracts import JournalState, LockIdentity, TransactionHandle
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.manifest import ManifestStore
from literature_pipeline.vault.transaction import TransactionManager


def _write_failed() -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.OUTPUT_ROOT_NOT_WRITABLE,
            message="Registered transaction staging could not be written.",
            suggestion="Retain the transaction journal and staging directory for recovery.",
            retryable=True,
        )
    )


class VaultExporter:
    def write_staging(
        self,
        handle: TransactionHandle,
        prepared: PreparedOutput,
        lock: LockIdentity,
    ) -> None:
        manager = TransactionManager()
        manager._verify_lock(lock)
        if handle.run_id != lock.run_id:
            raise manager._ownership_error("Transaction handle belongs to a different run.")
        manager._validate_handle_shape(handle, lock)
        journal_path = handle.item_dir / ".transaction.json"
        item_identity = manager._checked_identity(handle.item_dir)
        staging_identity = manager._checked_identity(handle.staging_dir)
        journal_identity = manager._checked_identity(journal_path, directory=False)
        try:
            with ParentDirectoryHandle.open(handle.item_dir) as item_handle:
                journal = manager._read_journal(journal_path, item_handle)
                if (
                    journal.run_id != handle.run_id
                    or journal.operation is not handle.operation
                    or journal.state is not JournalState.STAGING_CREATED
                    or journal.staging_dir != handle.staging_dir.name
                    or journal.had_previous_generated != handle.had_previous_generated
                ):
                    raise manager._state_error(
                        "Transaction handle does not match the current journal."
                    )
                manager._require_current_handle_identities(
                    handle, journal_path, item_identity, staging_identity, journal_identity
                )
                with item_handle.open_child(handle.staging_dir.name) as staging_handle:
                    staging_handle.atomic_replace_bytes("article.md", prepared.article_bytes)
                    with staging_handle.mkdir_child("assets", exist_ok=False) as assets_handle:
                        for asset in prepared.assets:
                            if asset.original_name != asset.original_name.split("/")[-1]:
                                raise manager._state_error("Prepared asset name is not canonical.")
                            assets_handle.atomic_replace_bytes(
                                asset.original_name, asset.content, replace=False
                            )
                    staging_handle.atomic_replace_bytes(
                        "manifest.json", ManifestStore().serialize(prepared.manifest)
                    )
                    staging_handle.verify_path(handle.staging_dir)
                manager._require_current_handle_identities(
                    handle, journal_path, item_identity, staging_identity, journal_identity
                )
        except PipelineError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise _write_failed() from exc
