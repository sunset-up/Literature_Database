from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from literature_pipeline.conversion.output_builder import PreparedOutput
from literature_pipeline.domain.contracts import TransactionOperation
from literature_pipeline.domain.errors import (
    ErrorCode,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.domain.models import ItemMetadata, MarkerAsset, SourceSnapshot
from literature_pipeline.domain.warnings import merge_warnings
from literature_pipeline.locking.write_lock import SimpleWriteLock
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.exporter import VaultExporter
from literature_pipeline.vault.frontmatter import (
    build_frontmatter,
    serialize_frontmatter,
    split_article,
)
from literature_pipeline.vault.generated_validator import GeneratedOutputValidator
from literature_pipeline.vault.manifest import ManifestStore
from literature_pipeline.vault.metadata_sync import MetadataSynchronizer
from literature_pipeline.vault.notes import initialize_notes_after_commit
from literature_pipeline.vault.transaction import TransactionManager
from tests.unit.vault.test_manifest import manifest


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _metadata(title: str) -> ItemMetadata:
    return ItemMetadata(
        item_key="ABCD2345",
        title=title,
        authors=("Author",),
        year="2026",
        publication="Journal",
        doi="10.1/example",
        collection_keys=("CLLC2345",),
        collection_paths=("Topic/Papers",),
    )


def _install_generated(item: Path) -> tuple[bytes, bytes, object]:
    generated = item / "generated"
    assets = generated / "assets"
    assets.mkdir(parents=True)
    asset = b"stable-png"
    (assets / "image-0001.png").write_bytes(asset)
    body = b"Stable body\n\n![](assets/image-0001.png)\n"
    old = manifest()
    fields = build_frontmatter(
        _metadata("Old title"),
        attachment_key=old.item.attachment_item_key,
        source_sha256=old.source.sha256,
        converted_at=old.converted_at,
    )
    article = serialize_frontmatter(fields) + b"\n" + body
    old = old.model_copy(
        update={
            "outputs": old.outputs.model_copy(
                update={
                    "article_sha256": _sha256(article),
                    "body_sha256": _sha256(body),
                    "asset_count": 1,
                }
            )
        }
    )
    (generated / "article.md").write_bytes(article)
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(old))
    return article, asset, old


def _case(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    item = vault / "_items" / "ABCD2345"
    item.mkdir(parents=True)
    old_article, old_asset, old_manifest = _install_generated(item)
    (item / "notes.md").write_bytes(b"notes-owned\x00unchanged")
    (item / "derived").mkdir()
    (item / "derived" / "index.bin").write_bytes(b"derived-owned\x00unchanged")
    lock = SimpleWriteLock(tmp_path / "state").acquire(vault, "metadata-r1", "refresh-metadata")
    return vault, item, lock, old_article, old_asset, old_manifest


def _hash_owned(item: Path) -> tuple[str, str]:
    return (
        _sha256((item / "notes.md").read_bytes()),
        _sha256((item / "derived" / "index.bin").read_bytes()),
    )


def _prepare(item: Path, refreshed_at: datetime):
    return MetadataSynchronizer().prepare(
        item / "generated",
        _metadata("Refreshed title"),
        SourceSnapshot(size=99, mtime_ns=100, sha256="9" * 64),
        refreshed_at,
    )


@pytest.mark.parametrize("notes_exist", [True, False], ids=["existing-notes", "deleted-notes"])
def test_metadata_refresh_never_initializes_notes_and_preserves_owned_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notes_exist: bool
) -> None:
    vault, item, lock, old_article, old_asset, old_manifest = _case(tmp_path)
    if not notes_exist:
        (item / "notes.md").unlink()
    notes_before = (item / "notes.md").read_bytes() if notes_exist else None
    derived_before = _sha256((item / "derived" / "index.bin").read_bytes())

    def reject_notes_initialization(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("metadata refresh must not initialize notes")

    monkeypatch.setattr(
        "literature_pipeline.vault.notes.initialize_notes_after_commit",
        reject_notes_initialization,
    )
    refreshed_at = datetime(2026, 7, 11, 12, 30, 45, 999999, tzinfo=UTC)
    prepared = _prepare(item, refreshed_at)
    manager = TransactionManager()

    handle = manager.begin(
        vault,
        "ABCD2345",
        "metadata-r1",
        TransactionOperation.METADATA_REFRESH,
        lock,
    )
    VaultExporter().write_staging(handle, prepared, lock)
    validation = GeneratedOutputValidator().validate(handle.staging_dir, prepared.manifest)
    validation.raise_for_error()
    manager.mark_staging_validated(handle, lock)
    promotion = manager.promote(handle, lock)
    metadata_warning = WarningProblem(
        code=WarningCode.PDF_METADATA_MISMATCH,
        message="metadata warning",
        suggestion="review metadata",
    )
    warnings = merge_warnings(
        (metadata_warning,),
        prepared.warnings,
        validation.warnings,
        promotion.warnings,
        (metadata_warning,),
    )

    generated = item / "generated"
    new_article = (generated / "article.md").read_bytes()
    new_manifest = ManifestStore().load(generated)
    assert split_article(new_article).body == split_article(old_article).body
    assert (generated / "assets" / "image-0001.png").read_bytes() == old_asset
    assert new_manifest.converted_at == old_manifest.converted_at
    assert new_manifest.metadata_refreshed_at == refreshed_at.replace(microsecond=0)
    assert new_manifest.source.sha256 == "9" * 64
    assert ((item / "notes.md").read_bytes() if notes_exist else None) == notes_before
    assert (item / "notes.md").exists() is notes_exist
    assert _sha256((item / "derived" / "index.bin").read_bytes()) == derived_before
    assert GeneratedOutputValidator().validate(generated, new_manifest).valid is True
    assert [warning.code for warning in warnings] == [
        WarningCode.PDF_METADATA_MISMATCH,
    ]
    assert not (item / ".transaction.json").exists()


def test_full_conversion_commit_survives_real_notes_initialization_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_item = tmp_path / "seed" / "ABCD2345"
    seed_item.mkdir(parents=True)
    article, asset, full_manifest = _install_generated(seed_item)
    prepared = PreparedOutput(
        article_bytes=article,
        assets=(
            MarkerAsset(
                original_name="image-0001.png",
                content=asset,
                source_index=0,
            ),
        ),
        manifest=full_manifest,
        warnings=(),
    )
    vault = tmp_path / "full-vault"
    vault.mkdir()
    lock = SimpleWriteLock(tmp_path / "full-state").acquire(
        vault, "full-r1", "convert"
    )
    manager = TransactionManager()
    handle = manager.begin(
        vault,
        "ABCD2345",
        "full-r1",
        TransactionOperation.FULL_CONVERSION,
        lock,
    )
    VaultExporter().write_staging(handle, prepared, lock)
    validation = GeneratedOutputValidator().validate(handle.staging_dir, prepared.manifest)
    validation.raise_for_error()
    manager.mark_staging_validated(handle, lock)
    promotion = manager.promote(handle, lock)

    original_write = ParentDirectoryHandle.atomic_replace_bytes

    def fail_notes_write(handle, name, payload, *, replace=True, pre_publish=None):
        if name == "notes.md":
            raise OSError("notes creation failed after committed full conversion")
        return original_write(
            handle,
            name,
            payload,
            replace=replace,
            pre_publish=pre_publish,
        )

    monkeypatch.setattr(ParentDirectoryHandle, "atomic_replace_bytes", fail_notes_write)
    notes = initialize_notes_after_commit(
        handle.item_dir,
        "ABCD2345",
        lock,
        full_conversion_committed=True,
        had_historical_success_manifest=False,
    )
    warnings = merge_warnings(
        prepared.warnings,
        validation.warnings,
        promotion.warnings,
        notes.warnings,
    )

    generated = handle.item_dir / "generated"
    committed_manifest = ManifestStore().load(generated)
    assert GeneratedOutputValidator().validate(generated, committed_manifest).valid is True
    assert not (handle.item_dir / "notes.md").exists()
    assert [warning.code for warning in warnings] == [
        WarningCode.NOTES_INITIALIZATION_FAILED
    ]
    assert not (handle.item_dir / ".transaction.json").exists()


def test_failed_metadata_promotion_restores_old_generated_and_owned_hashes(
    tmp_path: Path,
) -> None:
    vault, item, lock, old_article, old_asset, old_manifest = _case(tmp_path)
    owned_before = _hash_owned(item)
    prepared = _prepare(item, datetime(2026, 7, 11, 12, tzinfo=UTC))
    validation_results = iter((False, True))
    manager = TransactionManager(validate_generated=lambda _path: next(validation_results))
    handle = manager.begin(
        vault,
        "ABCD2345",
        "metadata-r1",
        TransactionOperation.METADATA_REFRESH,
        lock,
    )
    VaultExporter().write_staging(handle, prepared, lock)
    validation = GeneratedOutputValidator().validate(handle.staging_dir, prepared.manifest)
    validation.raise_for_error()
    manager.mark_staging_validated(handle, lock)

    with pytest.raises(PipelineError) as exc_info:
        manager.promote(handle, lock)

    assert exc_info.value.problem.code is ErrorCode.TRANSACTION_PROMOTION_FAILED
    generated = item / "generated"
    assert (generated / "article.md").read_bytes() == old_article
    assert (generated / "assets" / "image-0001.png").read_bytes() == old_asset
    assert ManifestStore().load(generated) == old_manifest
    assert _hash_owned(item) == owned_before
