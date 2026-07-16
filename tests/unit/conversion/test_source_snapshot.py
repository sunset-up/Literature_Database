import hashlib
import os
from pathlib import Path

import pytest

import literature_pipeline.conversion.source_snapshot as source_snapshot_module
from literature_pipeline.conversion.source_snapshot import snapshot_source_pdf
from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.domain.models import SelectedAttachment, SourceFileIdentity


def identity(path: Path) -> SourceFileIdentity:
    value = path.stat()
    return SourceFileIdentity(
        device=value.st_dev,
        inode=value.st_ino,
        size=value.st_size,
        mtime_ns=value.st_mtime_ns,
    )


def test_snapshot_matches_validated_identity(tmp_path: Path) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-content")
    result = snapshot_source_pdf(pdf, identity(pdf))
    assert result.size == len(b"%PDF-content")
    assert result.sha256 != "0" * 64


def test_snapshot_accepts_selected_attachment_from_resolver(tmp_path: Path) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-content")
    selected = SelectedAttachment(
        parent_item_key="ABCD2345",
        attachment_key="EFGH6789",
        title="Paper",
        content_type="application/pdf",
        stored_filename="paper.pdf",
        attachment_kind="stored",
        is_primary_full_text=True,
        accessible=True,
        source_path=pdf,
        source_identity=identity(pdf),
        selection_reason="preferred_full_text_pdf",
    )
    assert snapshot_source_pdf(pdf, selected).size == pdf.stat().st_size


def test_post_validation_replacement_is_rejected(tmp_path: Path) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-old")
    expected = identity(pdf)
    pdf.unlink()
    pdf.write_bytes(b"%PDF-new")
    with pytest.raises(PipelineError) as exc_info:
        snapshot_source_pdf(pdf, expected)
    assert exc_info.value.problem.code == ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE


def test_in_place_change_during_first_hash_retries_real_file_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-old")
    expected = identity(pdf)
    original = source_snapshot_module._sha256_handle
    calls = 0

    def change_once(descriptor: int) -> str:
        nonlocal calls
        calls += 1
        digest = original(descriptor)
        if calls == 1:
            pdf.write_bytes(b"%PDF-new-content")
        return digest

    monkeypatch.setattr(source_snapshot_module, "_sha256_handle", change_once)
    result = snapshot_source_pdf(pdf, expected)
    assert result.size == len(b"%PDF-new-content")
    assert calls == 2


def test_retry_rejects_stable_non_pdf_written_during_first_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-old")
    expected = identity(pdf)
    original = source_snapshot_module._sha256_handle
    calls = 0

    def replace_content_once(descriptor: int) -> str:
        nonlocal calls
        calls += 1
        digest = original(descriptor)
        if calls == 1:
            pdf.write_bytes(b"plain text")
        return digest

    monkeypatch.setattr(source_snapshot_module, "_sha256_handle", replace_content_once)
    with pytest.raises(PipelineError) as exc_info:
        snapshot_source_pdf(pdf, expected)
    assert exc_info.value.problem.code == ErrorCode.PDF_SIGNATURE_INVALID
    assert "plain text" not in exc_info.value.problem.message
    assert calls == 2


def test_second_in_place_change_maps_to_structured_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-base")
    expected = identity(pdf)
    original = source_snapshot_module._sha256_handle
    calls = 0

    def always_change(descriptor: int) -> str:
        nonlocal calls
        calls += 1
        digest = original(descriptor)
        pdf.write_bytes(f"%PDF-change-{calls}".encode())
        return digest

    monkeypatch.setattr(source_snapshot_module, "_sha256_handle", always_change)
    with pytest.raises(PipelineError) as exc_info:
        snapshot_source_pdf(pdf, expected)
    assert exc_info.value.problem.code == ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE
    assert exc_info.value.problem.retryable is True
    assert calls == 2


def test_same_size_and_mtime_can_still_have_different_hash(tmp_path: Path) -> None:
    first = tmp_path / "first.pdf"
    second = tmp_path / "second.pdf"
    first.write_bytes(b"%PDF-one")
    second.write_bytes(b"%PDF-two")
    stamp = 1_700_000_000_000_000_000
    os.utime(first, ns=(stamp, stamp))
    os.utime(second, ns=(stamp, stamp))
    one = snapshot_source_pdf(first, identity(first))
    two = snapshot_source_pdf(second, identity(second))
    assert (one.size, one.mtime_ns) == (two.size, two.mtime_ns)
    assert one.sha256 != two.sha256


def test_snapshot_writes_stable_copy_from_same_read(tmp_path: Path) -> None:
    pdf = tmp_path / "paper.pdf"
    content = b"%PDF-stable-copy-content"
    pdf.write_bytes(content)
    workdir = tmp_path / "work"
    workdir.mkdir()
    stable_copy = workdir / "source.pdf"

    result = snapshot_source_pdf(pdf, identity(pdf), stable_copy=stable_copy)

    assert stable_copy.read_bytes() == content
    assert result.sha256 == hashlib.sha256(stable_copy.read_bytes()).hexdigest()


def test_stable_copy_target_must_be_directly_inside_existing_workdir(
    tmp_path: Path,
) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-content")
    workdir = tmp_path / "work"
    workdir.mkdir()

    with pytest.raises(ValueError, match="stable copy"):
        snapshot_source_pdf(
            pdf,
            identity(pdf),
            stable_copy=workdir / "nested" / "source.pdf",
        )

    assert not (workdir / "nested").exists()


def test_failed_stable_copy_leaves_no_partial_or_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-content")
    workdir = tmp_path / "work"
    workdir.mkdir()
    stable_copy = workdir / "source.pdf"
    original_replace = source_snapshot_module.os.replace

    def fail_replace(source: Path | str, target: Path | str) -> None:
        if Path(target) == stable_copy:
            raise OSError("replace failed")
        original_replace(source, target)

    monkeypatch.setattr(source_snapshot_module.os, "replace", fail_replace)

    with pytest.raises(PipelineError) as exc_info:
        snapshot_source_pdf(pdf, identity(pdf), stable_copy=stable_copy)

    assert exc_info.value.problem.code == ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE
    assert not stable_copy.exists()
    assert list(workdir.iterdir()) == []
