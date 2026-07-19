from __future__ import annotations

from pathlib import Path

from literature_pipeline.domain.contracts import LockIdentity, NotesInitializationResult
from literature_pipeline.domain.errors import PipelineError, WarningCode, WarningProblem
from literature_pipeline.locking.write_lock import SimpleWriteLock
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.paths import item_directory
from literature_pipeline.vault.transaction import TransactionManager


def _template(item_key: str) -> bytes:
    return f"---\nzotero_item_key: {item_key}\n---\n\n# \u6211\u7684\u7b14\u8bb0\n".encode()


def _warning() -> WarningProblem:
    return WarningProblem(
        code=WarningCode.NOTES_INITIALIZATION_FAILED,
        message="The committed conversion succeeded, but notes.md could not be initialized.",
        suggestion="Run init-notes after checking Vault permissions.",
    )


def _verify_owner(item_dir: Path, item_key: str, lock: LockIdentity) -> Path:
    manager = TransactionManager()
    manager._verify_lock(lock)
    expected = item_directory(lock.vault, item_key)
    if item_dir.absolute() != expected or item_dir.name != item_key:
        raise manager._ownership_error("Notes path does not belong to the locked Vault item.")
    manager._checked_identity(item_dir)
    return expected


def _create_once(item_dir: Path, item_key: str, lock: LockIdentity) -> NotesInitializationResult:
    verified = _verify_owner(item_dir, item_key, lock)
    locks = SimpleWriteLock(lock.lock_path.parents[2])

    def reverify_before_publish() -> None:
        _verify_owner(item_dir, item_key, lock)

    try:
        with locks._operation_guard(locks._guard_path(lock.lock_path)):
            _verify_owner(item_dir, item_key, lock)
            with ParentDirectoryHandle.open(verified) as item_handle:
                item_handle.verify_path(verified)
                if "notes.md" in item_handle.list_names():
                    return NotesInitializationResult(created=False)
                item_handle.atomic_replace_bytes(
                    "notes.md",
                    _template(item_key),
                    replace=False,
                    pre_publish=reverify_before_publish,
                )
                item_handle.verify_path(verified)
        return NotesInitializationResult(created=True)
    except FileExistsError:
        return NotesInitializationResult(created=False)
    except (OSError, RuntimeError, ValueError, PipelineError):
        return NotesInitializationResult(created=False, warnings=(_warning(),))


def initialize_notes_after_commit(
    item_dir: Path,
    item_key: str,
    lock: LockIdentity,
    *,
    full_conversion_committed: bool,
    had_historical_success_manifest: bool,
) -> NotesInitializationResult:
    _verify_owner(item_dir, item_key, lock)
    if not full_conversion_committed or had_historical_success_manifest:
        return NotesInitializationResult(created=False)
    return _create_once(item_dir, item_key, lock)


def initialize_notes_explicitly(
    item_dir: Path, item_key: str, lock: LockIdentity
) -> NotesInitializationResult:
    return _create_once(item_dir, item_key, lock)
