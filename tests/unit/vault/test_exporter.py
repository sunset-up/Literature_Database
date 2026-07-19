import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from literature_pipeline.conversion.output_builder import PreparedOutput
from literature_pipeline.domain.contracts import LockIdentity, TransactionOperation
from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.domain.models import MarkerAsset
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.exporter import VaultExporter
from literature_pipeline.vault.manifest import ManifestStore
from literature_pipeline.vault.transaction import Journal, TransactionManager
from tests.unit.vault.test_manifest import manifest


def _lock(vault: Path) -> LockIdentity:
    path = vault / ".literature-pipeline.lock"
    started = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "vault": str(vault.resolve()),
                "run_id": "r1",
                "pid": 42,
                "process_started_at": "2026-01-02T03:04:05Z",
            }
        ),
        encoding="utf-8",
    )
    value = path.stat()
    return LockIdentity(
        vault=vault.resolve(),
        lock_path=path,
        run_id="r1",
        pid=42,
        process_started_at=started,
        file_identity=f"{value.st_dev}:{value.st_ino}:{value.st_size}:{value.st_mtime_ns}",
    )


def _prepared() -> PreparedOutput:
    return PreparedOutput(
        article_bytes=b"---\ntitle: T\n---\n\nBody\n",
        assets=(MarkerAsset(original_name="image-0001.png", content=b"png", source_index=0),),
        manifest=manifest(),
        warnings=(),
    )


def _begin(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    lock = _lock(vault)
    handle = TransactionManager().begin(
        vault, "ABCD2345", "r1", TransactionOperation.FULL_CONVERSION, lock
    )
    return lock, handle


def test_exporter_writes_only_registered_staging_layout(tmp_path: Path) -> None:
    lock, handle = _begin(tmp_path)
    exporter = VaultExporter()
    assert {name for name in dir(exporter) if not name.startswith("_")} == {"write_staging"}
    exporter.write_staging(handle, _prepared(), lock)
    assert (handle.staging_dir / "article.md").read_bytes() == _prepared().article_bytes
    assert (handle.staging_dir / "assets" / "image-0001.png").read_bytes() == b"png"
    assert ManifestStore().load(handle.staging_dir) == manifest()
    assert not (handle.staging_dir / "generated").exists()


@pytest.mark.parametrize("change", ["run_id", "operation", "staging_dir", "item_dir"])
def test_exporter_rejects_forged_or_noncurrent_handle(tmp_path: Path, change: str) -> None:
    lock, handle = _begin(tmp_path)
    updates = {
        "run_id": "other",
        "operation": TransactionOperation.METADATA_REFRESH,
        "staging_dir": handle.item_dir / ".staging-other",
        "item_dir": handle.item_dir.with_name("EFGH2345"),
    }
    forged = handle.model_copy(update={change: updates[change]})
    with pytest.raises(PipelineError) as exc_info:
        VaultExporter().write_staging(forged, _prepared(), lock)
    assert exc_info.value.problem.code in {
        ErrorCode.LOCK_OWNERSHIP_MISMATCH,
        ErrorCode.TRANSACTION_STATE_MISMATCH,
    }
    assert list(handle.staging_dir.iterdir()) == []


def test_exporter_rejects_noncurrent_journal_and_preserves_evidence(tmp_path: Path) -> None:
    lock, handle = _begin(tmp_path)
    path = handle.item_dir / ".transaction.json"
    journal = Journal.model_validate_json(path.read_bytes())
    path.write_bytes(
        (journal.model_copy(update={"operation": TransactionOperation.METADATA_REFRESH}))
        .model_dump_json()
        .encode()
    )
    with pytest.raises(PipelineError):
        VaultExporter().write_staging(handle, _prepared(), lock)
    assert path.exists() and handle.staging_dir.exists()


def test_exporter_interrupted_write_preserves_journal_and_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock, handle = _begin(tmp_path)

    def fail_serialize(*_args: object) -> bytes:
        raise OSError("disk full")

    monkeypatch.setattr(ManifestStore, "serialize", fail_serialize)
    with pytest.raises(PipelineError):
        VaultExporter().write_staging(handle, _prepared(), lock)
    assert (handle.item_dir / ".transaction.json").exists()
    assert handle.staging_dir.exists()


def test_exporter_rejects_lock_ownership_mismatch(tmp_path: Path) -> None:
    lock, handle = _begin(tmp_path)
    with pytest.raises(PipelineError) as exc_info:
        VaultExporter().write_staging(
            handle,
            _prepared(),
            lock.model_copy(update={"run_id": "other"}),
        )
    assert exc_info.value.problem.code is ErrorCode.LOCK_OWNERSHIP_MISMATCH
    assert list(handle.staging_dir.iterdir()) == []


def test_exporter_rejects_staging_replacement_during_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock, handle = _begin(tmp_path)
    original = ParentDirectoryHandle.atomic_replace_bytes
    swapped = False

    def replace_then_swap(
        directory: ParentDirectoryHandle,
        name: str,
        payload: bytes,
        *,
        replace: bool = True,
    ) -> None:
        nonlocal swapped
        original(directory, name, payload, replace=replace)
        if name == "article.md" and not swapped:
            swapped = True
            directory.verify_path(handle.staging_dir)
            raise OSError("staging path replaced")

    monkeypatch.setattr(ParentDirectoryHandle, "atomic_replace_bytes", replace_then_swap)
    with pytest.raises(PipelineError) as exc_info:
        VaultExporter().write_staging(handle, _prepared(), lock)
    assert exc_info.value.problem.code is ErrorCode.OUTPUT_ROOT_NOT_WRITABLE
    assert (handle.item_dir / ".transaction.json").exists()
    assert handle.staging_dir.exists()
