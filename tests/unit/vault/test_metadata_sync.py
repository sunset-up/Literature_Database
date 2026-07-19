from datetime import UTC, datetime
from pathlib import Path

import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.domain.models import ItemMetadata, MarkerAsset, SourceSnapshot
from literature_pipeline.vault._directory_handle import ParentDirectoryHandle
from literature_pipeline.vault.frontmatter import split_article
from literature_pipeline.vault.manifest import ManifestStore
from literature_pipeline.vault.metadata_sync import MetadataSynchronizer
from tests.unit.vault.test_manifest import manifest


def _metadata(title: str = "New title") -> ItemMetadata:
    return ItemMetadata(
        item_key="ABCD2345",
        title=title,
        authors=("New Author",),
        year="2026",
        publication=None,
        doi=None,
        collection_keys=("CLLC2345",),
        collection_paths=("New/Path",),
    )


def _generated(tmp_path: Path, body: bytes) -> tuple[Path, object]:
    generated = tmp_path / "generated"
    assets = generated / "assets"
    assets.mkdir(parents=True)
    (assets / "image-0001.png").write_bytes(b"png")
    normalized_body = body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    old = manifest().model_copy(
        update={
            "outputs": manifest().outputs.model_copy(
                update={"body_sha256": __import__("hashlib").sha256(normalized_body).hexdigest()}
            )
        }
    )
    article = (
        b"---\r\ntitle: Old\r\nzotero_item_key: ABCD2345\r\n"
        b"zotero_attachment_key: EFGH6789\r\n"
        b"converted_at: '2026-07-10T11:00:00Z'\r\n---\r\n\r\n" + body
    )
    (generated / "article.md").write_bytes(article)
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(old))
    return generated, old


@pytest.mark.parametrize("body", [b"", b"Body\r\nline\r\n", b"\nBody-owned LF\n"])
def test_refresh_preserves_normalized_body_assets_and_converted_at(
    tmp_path: Path, body: bytes
) -> None:
    generated, old = _generated(tmp_path, body)
    refreshed_at = datetime(2026, 7, 10, 12, 0, 0, 999, tzinfo=UTC)
    prepared = MetadataSynchronizer().prepare(
        generated,
        _metadata(),
        SourceSnapshot(size=99, mtime_ns=100, sha256="9" * 64),
        refreshed_at,
    )
    expected_body = body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    assert split_article(prepared.article_bytes).body == expected_body
    assert prepared.assets == (
        MarkerAsset(original_name="image-0001.png", content=b"png", source_index=0),
    )
    assert prepared.manifest.converted_at == old.converted_at
    assert prepared.manifest.metadata_refreshed_at == refreshed_at.replace(microsecond=0)
    assert prepared.manifest.source.sha256 == "9" * 64
    assert (
        prepared.manifest.outputs.body_sha256
        == __import__("hashlib").sha256(expected_body).hexdigest()
    )


def test_refresh_rejects_existing_body_hash_mismatch(tmp_path: Path) -> None:
    generated, _old = _generated(tmp_path, b"changed")
    raw = ManifestStore().load(generated)
    bad = raw.model_copy(
        update={"outputs": raw.outputs.model_copy(update={"body_sha256": "0" * 64})}
    )
    (generated / "manifest.json").write_bytes(ManifestStore().serialize(bad))
    with pytest.raises(PipelineError) as exc_info:
        MetadataSynchronizer().prepare(
            generated,
            _metadata(),
            SourceSnapshot(size=99, mtime_ns=100, sha256="9" * 64),
            datetime(2026, 7, 10, 12, tzinfo=UTC),
        )
    assert exc_info.value.problem.code is ErrorCode.METADATA_REFRESH_BODY_CHANGED


def test_refresh_rejects_reparse_assets_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    generated, _old = _generated(tmp_path, b"")
    original = ParentDirectoryHandle.open_child

    def flagged(handle: ParentDirectoryHandle, name: str) -> ParentDirectoryHandle:
        if name == "assets":
            raise OSError("assets is a reparse point")
        return original(handle, name)

    monkeypatch.setattr(ParentDirectoryHandle, "open_child", flagged)
    with pytest.raises(PipelineError) as exc_info:
        MetadataSynchronizer().prepare(
            generated,
            _metadata(),
            SourceSnapshot(size=99, mtime_ns=100, sha256="9" * 64),
            datetime(2026, 7, 10, 12, tzinfo=UTC),
        )
    assert exc_info.value.problem.code is ErrorCode.MARKER_OUTPUT_INVALID


def test_refresh_rejects_noncanonical_disk_manifest(tmp_path: Path) -> None:
    generated, _old = _generated(tmp_path, b"")
    manifest_value = ManifestStore().load(generated)
    (generated / "manifest.json").write_text(
        manifest_value.model_dump_json(indent=2), encoding="utf-8"
    )
    with pytest.raises(PipelineError) as exc_info:
        MetadataSynchronizer().prepare(
            generated,
            _metadata(),
            SourceSnapshot(size=99, mtime_ns=100, sha256="9" * 64),
            datetime(2026, 7, 10, 12, tzinfo=UTC),
        )
    assert exc_info.value.problem.code is ErrorCode.MARKER_OUTPUT_INVALID


def test_refresh_rejects_metadata_for_another_item(tmp_path: Path) -> None:
    generated, _old = _generated(tmp_path, b"")
    with pytest.raises(PipelineError) as exc_info:
        MetadataSynchronizer().prepare(
            generated,
            _metadata().model_copy(update={"item_key": "IJKL2345"}),
            SourceSnapshot(size=99, mtime_ns=100, sha256="9" * 64),
            datetime(2026, 7, 10, 12, tzinfo=UTC),
        )
    assert exc_info.value.problem.code is ErrorCode.INVALID_REQUEST


def test_refresh_rejects_retained_frontmatter_ownership_mismatch(tmp_path: Path) -> None:
    generated, _old = _generated(tmp_path, b"")
    article = (generated / "article.md").read_bytes().replace(b"EFGH6789", b"IJKL2345")
    (generated / "article.md").write_bytes(article)
    with pytest.raises(PipelineError) as exc_info:
        MetadataSynchronizer().prepare(
            generated,
            _metadata(),
            SourceSnapshot(size=99, mtime_ns=100, sha256="9" * 64),
            datetime(2026, 7, 10, 12, tzinfo=UTC),
        )
    assert exc_info.value.problem.code is ErrorCode.MARKER_OUTPUT_INVALID


def test_refresh_uses_one_anchored_handle_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    generated, _old = _generated(tmp_path, b"")
    original_path_read = Path.read_bytes

    def reject_path_reads(path: Path) -> bytes:
        if path.is_relative_to(generated):
            raise AssertionError("unsafe pathname read")
        return original_path_read(path)

    reads: list[str] = []
    original_handle_read = ParentDirectoryHandle.read_bytes

    def track(handle: ParentDirectoryHandle, name: str) -> bytes:
        reads.append(name)
        return original_handle_read(handle, name)

    monkeypatch.setattr(Path, "read_bytes", reject_path_reads)
    monkeypatch.setattr(ParentDirectoryHandle, "read_bytes", track)
    MetadataSynchronizer().prepare(
        generated,
        _metadata(),
        SourceSnapshot(size=99, mtime_ns=100, sha256="9" * 64),
        datetime(2026, 7, 10, 12, tzinfo=UTC),
    )
    assert reads == ["manifest.json", "article.md", "image-0001.png"]


@pytest.mark.parametrize("component", ["manifest.json", "article.md", "assets", "asset"])
def test_refresh_fails_closed_on_component_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, component: str
) -> None:
    generated, _old = _generated(tmp_path, b"")
    original_read = ParentDirectoryHandle.read_bytes
    original_open = ParentDirectoryHandle.open_child

    def changed_read(handle: ParentDirectoryHandle, name: str) -> bytes:
        payload = original_read(handle, name)
        expected = "image-0001.png" if component == "asset" else component
        if name == expected:
            raise OSError("identity changed")
        return payload

    def changed_open(handle: ParentDirectoryHandle, name: str) -> ParentDirectoryHandle:
        child = original_open(handle, name)
        if component == "assets" and name == "assets":
            child.close()
            raise OSError("assets changed")
        return child

    monkeypatch.setattr(ParentDirectoryHandle, "read_bytes", changed_read)
    monkeypatch.setattr(ParentDirectoryHandle, "open_child", changed_open)
    with pytest.raises(PipelineError) as exc_info:
        MetadataSynchronizer().prepare(
            generated,
            _metadata(),
            SourceSnapshot(size=99, mtime_ns=100, sha256="9" * 64),
            datetime(2026, 7, 10, 12, tzinfo=UTC),
        )
    assert exc_info.value.problem.code is ErrorCode.MARKER_OUTPUT_INVALID
