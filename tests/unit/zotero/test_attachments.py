import os
import subprocess
import sys
from pathlib import Path
from typing import Literal

import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError, WarningCode
from literature_pipeline.domain.models import AttachmentCandidate, ResolvedAttachment
from literature_pipeline.zotero.attachments import (
    candidate_sort_key,
    choose_default,
    derive_selection_reason,
    discover_all_pdf_candidates,
)
from literature_pipeline.zotero.attachments import (
    validate_selected_candidate as _validate_selected_candidate,
)


def attachment_row(
    key: str,
    filename: str | None,
    content_type: str | None,
    *,
    title: str | None = "Full Text",
    kind: Literal["stored", "linked"] = "stored",
    parent_item_key: str = "ABCD2345",
    primary: bool = False,
    accessible: bool = True,
) -> AttachmentCandidate:
    return AttachmentCandidate(
        parent_item_key=parent_item_key,
        attachment_key=key,
        title=title,
        content_type=content_type,
        stored_filename=filename,
        attachment_kind=kind,
        is_primary_full_text=primary,
        accessible=accessible,
    )


def write_pdf(storage: Path, key: str, filename: str, content: bytes = b"%PDF-1.7\n") -> Path:
    pdf = storage / key / filename
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(content)
    return pdf


def validate_selected_candidate(
    storage: Path,
    selected: AttachmentCandidate,
    *,
    selection_candidates: tuple[AttachmentCandidate, ...] | None = None,
    explicit_override: bool = False,
    expected_parent_item_key: str | None = None,
) -> ResolvedAttachment:
    return _validate_selected_candidate(
        storage,
        selected,
        selection_candidates=(
            (selected,) if selection_candidates is None else selection_candidates
        ),
        explicit_override=explicit_override,
        expected_parent_item_key=expected_parent_item_key,
    )


@pytest.mark.parametrize(
    ("filename", "content_type", "discovered"),
    [
        ("paper.pdf", "application/pdf", True),
        ("paper.bin", " Application/PDF; charset=binary ", True),
        ("paper.bin", "application/pdf", True),
        ("paper.PDF", "application/octet-stream", True),
        ("paper.bin", "application/octet-stream", False),
    ],
)
def test_discovery_uses_mime_or_extension(
    filename: str, content_type: str, discovered: bool
) -> None:
    row = attachment_row("PDF23456", filename, content_type)
    assert bool(discover_all_pdf_candidates([row])) is discovered


def test_discovery_is_deterministically_sorted_by_frozen_ranking() -> None:
    rows = [
        attachment_row("PDF23459", "a.pdf", "application/pdf", title="Neutral"),
        attachment_row(
            "PDF23458", "b.pdf", "application/pdf", title="Supplementary Full Text"
        ),
        attachment_row(
            "PDF23457", "c.pdf", "application/pdf", title="Appendix", primary=True
        ),
        attachment_row("PDF23456", "d.pdf", "application/pdf", title="Publisher Version"),
    ]
    assert [row.attachment_key for row in discover_all_pdf_candidates(reversed(rows))] == [
        "PDF23457",
        "PDF23456",
        "PDF23458",
        "PDF23459",
    ]


@pytest.mark.parametrize(
    "title", ["Supplementary", "Supporting Information", "Appendix", "附件", "补充材料"]
)
def test_supplementary_title_hints_are_demoted(title: str) -> None:
    neutral = attachment_row("PDF23456", "a.pdf", "application/pdf", title="Article")
    demoted = attachment_row("PDF23457", "b.pdf", "application/pdf", title=title)
    assert choose_default([demoted, neutral]) == neutral


def test_title_tie_breaker_uses_unicode_nfc_casefold_then_key() -> None:
    composed = attachment_row("PDF23457", "a.pdf", "application/pdf", title="Café")
    decomposed = attachment_row("PDF23456", "b.pdf", "application/pdf", title="CAFE\u0301")
    assert candidate_sort_key(composed)[:-1] == candidate_sort_key(decomposed)[:-1]
    assert choose_default([composed, decomposed]) == decomposed


def test_linked_full_text_never_becomes_default() -> None:
    linked = attachment_row(
        "LINK2345", None, "application/pdf", title="Publisher Full Text", kind="linked"
    )
    stored = attachment_row(
        "PDF23457", "supplement.pdf", "application/pdf", title="Supplementary Material"
    )
    candidates = discover_all_pdf_candidates([linked, stored])
    assert linked in candidates
    assert choose_default(candidates) == stored


def test_linked_only_has_no_default() -> None:
    linked = attachment_row("LINK2345", None, "application/pdf", kind="linked")
    assert choose_default(discover_all_pdf_candidates([linked])) is None


@pytest.mark.parametrize("primary", [True, False])
def test_primary_or_title_hint_has_preferred_full_text_reason(primary: bool) -> None:
    title = "Article" if primary else "Publisher Version"
    selected = attachment_row(
        "PDF23456", "paper.pdf", "application/pdf", title=title, primary=primary
    )
    candidates = (
        selected,
        attachment_row("PDF23457", "other.pdf", "application/pdf", title="Other"),
    )
    assert derive_selection_reason(candidates, selected) == "preferred_full_text_pdf"


def test_single_unhinted_stored_candidate_has_only_stored_reason() -> None:
    selected = attachment_row("PDF23456", "paper.pdf", "application/pdf", title="Article")
    assert derive_selection_reason((selected,), selected) == "only_stored_pdf"


def test_supplementary_tie_uses_deterministic_ranking_reason() -> None:
    first = attachment_row("PDF23456", "a.pdf", "application/pdf", title="Appendix")
    second = attachment_row("PDF23457", "b.pdf", "application/pdf", title="Appendix")
    selected = choose_default((second, first))
    assert selected is not None
    assert derive_selection_reason((second, first), selected) == "deterministic_pdf_ranking"


def test_explicit_override_has_explicit_reason() -> None:
    selected = attachment_row("PDF23456", "paper.pdf", "application/pdf")
    assert (
        derive_selection_reason((selected,), selected, explicit_override=True)
        == "explicit_attachment_override"
    )


def test_non_default_candidate_cannot_claim_default_reason() -> None:
    preferred = attachment_row("PDF23456", "preferred.pdf", "application/pdf", primary=True)
    other = attachment_row("PDF23457", "other.pdf", "application/pdf", title="Other")
    with pytest.raises(PipelineError) as exc_info:
        derive_selection_reason((preferred, other), other)
    assert exc_info.value.problem.code == ErrorCode.INVALID_REQUEST


@pytest.mark.parametrize(
    ("mime_pdf", "extension_pdf", "warning_expected"),
    [(True, True, False), (True, False, True), (False, True, True)],
)
def test_pdf_metadata_warning_matrix_for_discovered_candidates(
    tmp_path: Path, mime_pdf: bool, extension_pdf: bool, warning_expected: bool
) -> None:
    filename = "paper.pdf" if extension_pdf else "paper.bin"
    content_type = "application/pdf" if mime_pdf else "application/octet-stream"
    storage = tmp_path / "storage"
    path = write_pdf(storage, "PDF23456", filename)
    row = attachment_row("PDF23456", filename, content_type)
    reason = derive_selection_reason((row,), row)
    result = validate_selected_candidate(storage, row)
    assert result.attachment.source_path == path.resolve()
    assert result.attachment.source_identity.size == path.stat().st_size
    assert result.attachment.selection_reason == reason
    assert [warning.code for warning in result.warnings] == (
        [WarningCode.PDF_METADATA_MISMATCH] if warning_expected else []
    )


def test_metadata_neither_pdf_is_rejected_without_filesystem_access(tmp_path: Path) -> None:
    row = attachment_row("PDF23456", "paper.bin", "application/octet-stream")
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(tmp_path / "missing", row)
    assert exc_info.value.problem.code == ErrorCode.UNSUPPORTED_ATTACHMENT_TYPE


def test_mixed_case_parameterized_pdf_mime_validates_as_pdf(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    write_pdf(storage, "PDF23456", "paper.bin")
    row = attachment_row(
        "PDF23456", "paper.bin", " Application/PDF; charset=binary "
    )
    result = validate_selected_candidate(storage, row)
    assert [warning.code for warning in result.warnings] == [
        WarningCode.PDF_METADATA_MISMATCH
    ]


@pytest.mark.parametrize(
    "filename",
    [
        "../paper.pdf",
        "..\\paper.pdf",
        "C:/paper.pdf",
        "C:\\paper.pdf",
        "C:paper.pdf",
        "/tmp/paper.pdf",
        "\\\\server\\share\\paper.pdf",
        ".",
        "..",
    ],
)
def test_rejects_cross_platform_escape_filenames(tmp_path: Path, filename: str) -> None:
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            tmp_path / "storage",
            attachment_row("PDF23456", filename, "application/pdf"),
        )
    assert exc_info.value.problem.code == ErrorCode.INVALID_STORED_ATTACHMENT_PATH


@pytest.mark.parametrize("key", ["..", "BAD/KEY1", "C:KEY234"])
def test_rejects_unsafe_attachment_key_even_for_unvalidated_boundary_data(
    tmp_path: Path, key: str
) -> None:
    valid = attachment_row("PDF23456", "paper.pdf", "application/pdf")
    selected = valid.model_copy(update={"attachment_key": key})
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(tmp_path / "storage", selected)
    assert exc_info.value.problem.code == ErrorCode.INVALID_ATTACHMENT_KEY


def test_override_must_belong_to_expected_parent(tmp_path: Path) -> None:
    selected = attachment_row(
        "PDF23456", "paper.pdf", "application/pdf", parent_item_key="EFGH6789"
    )
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            tmp_path / "storage",
            selected,
            explicit_override=True,
            expected_parent_item_key="ABCD2345",
        )
    assert exc_info.value.problem.code == ErrorCode.INVALID_REQUEST


def test_explicit_override_reason_is_carried_by_resolved_attachment(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    write_pdf(storage, "PDF23456", "paper.pdf")
    selected = attachment_row("PDF23456", "paper.pdf", "application/pdf")
    result = validate_selected_candidate(
        storage,
        selected,
        explicit_override=True,
        expected_parent_item_key="ABCD2345",
    )
    assert result.attachment.selection_reason == "explicit_attachment_override"


def test_explicit_override_requires_parent_binding(tmp_path: Path) -> None:
    selected = attachment_row("PDF23456", "paper.pdf", "application/pdf")
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            tmp_path / "storage", selected, explicit_override=True
        )
    assert exc_info.value.problem.code == ErrorCode.INVALID_REQUEST


def test_validation_rejects_non_default_candidate(tmp_path: Path) -> None:
    preferred = attachment_row("PDF23456", "preferred.pdf", "application/pdf", primary=True)
    other = attachment_row("PDF23457", "other.pdf", "application/pdf", title="Other")
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            tmp_path / "storage",
            other,
            selection_candidates=(preferred, other),
        )
    assert exc_info.value.problem.code == ErrorCode.INVALID_REQUEST


def test_validation_requires_selection_context(tmp_path: Path) -> None:
    selected = attachment_row("PDF23456", "paper.pdf", "application/pdf")
    with pytest.raises(TypeError):
        _validate_selected_candidate(tmp_path / "storage", selected)  # type: ignore[call-arg]


def test_linked_override_is_unsupported(tmp_path: Path) -> None:
    selected = attachment_row("LINK2345", None, "application/pdf", kind="linked")
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            tmp_path / "storage",
            selected,
            explicit_override=True,
            expected_parent_item_key="ABCD2345",
        )
    assert exc_info.value.problem.code == ErrorCode.UNSUPPORTED_ATTACHMENT_TYPE


def test_inaccessible_metadata_maps_to_stable_problem(tmp_path: Path) -> None:
    selected = attachment_row(
        "PDF23456", "paper.pdf", "application/pdf", accessible=False
    )
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            tmp_path / "storage", selected
        )
    assert exc_info.value.problem.code == ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE


def test_missing_storage_root_maps_to_stable_problem(tmp_path: Path) -> None:
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            tmp_path / "missing",
            attachment_row("PDF23456", "paper.pdf", "application/pdf"),
        )
    assert exc_info.value.problem.code == ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE


def test_rejects_non_pdf_magic(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    write_pdf(storage, "PDF23456", "paper.pdf", b"not a pdf")
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            storage,
            attachment_row("PDF23456", "paper.pdf", "application/pdf"),
        )
    assert exc_info.value.problem.code == ErrorCode.PDF_SIGNATURE_INVALID


def test_file_symlink_escape_is_rejected(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    attachment_dir = storage / "PDF23456"
    attachment_dir.mkdir(parents=True)
    outside = write_pdf(tmp_path / "outside", "OTHER234", "outside.pdf")
    link = attachment_dir / "paper.pdf"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable on this platform: {exc}")
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            storage,
            attachment_row("PDF23456", "paper.pdf", "application/pdf"),
        )
    assert exc_info.value.problem.code == ErrorCode.ATTACHMENT_PATH_ESCAPE


def test_attachment_directory_symlink_or_junction_escape_is_rejected(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    outside_dir = tmp_path / "outside" / "PDF23456"
    outside_dir.mkdir(parents=True)
    (outside_dir / "paper.pdf").write_bytes(b"%PDF-1.7\n")
    link = storage / "PDF23456"
    try:
        os.symlink(outside_dir, link, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory links unavailable on this platform: {exc}")
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            storage,
            attachment_row("PDF23456", "paper.pdf", "application/pdf"),
        )
    assert exc_info.value.problem.code == ErrorCode.ATTACHMENT_PATH_ESCAPE


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junction behavior")
def test_windows_junction_escape_is_rejected(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    outside_dir = tmp_path / "outside" / "PDF23456"
    outside_dir.mkdir(parents=True)
    (outside_dir / "paper.pdf").write_bytes(b"%PDF-1.7\n")
    junction = storage / "PDF23456"
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside_dir)],
        check=False,
        capture_output=True,
        text=True,
    )
    if created.returncode != 0:
        pytest.skip(f"junctions unavailable: {created.stderr.strip()}")
    try:
        with pytest.raises(PipelineError) as exc_info:
            validate_selected_candidate(
                storage,
                attachment_row("PDF23456", "paper.pdf", "application/pdf"),
            )
        assert exc_info.value.problem.code == ErrorCode.ATTACHMENT_PATH_ESCAPE
    finally:
        os.rmdir(junction)


def test_filesystem_oserror_never_leaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original_resolve = Path.resolve
    storage = tmp_path / "storage"

    def fail_root(self: Path, strict: bool = False) -> Path:
        if self == storage:
            raise PermissionError("sensitive filesystem detail")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fail_root)
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            storage,
            attachment_row("PDF23456", "paper.pdf", "application/pdf"),
        )
    assert exc_info.value.problem.code == ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE
    assert "sensitive filesystem detail" not in exc_info.value.problem.message


def test_path_resolution_runtime_error_never_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_resolve = Path.resolve
    storage = tmp_path / "storage"
    storage.mkdir()

    def fail_attachment_dir(self: Path, strict: bool = False) -> Path:
        if self == storage / "PDF23456":
            raise RuntimeError("symlink loop detail")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fail_attachment_dir)
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            storage,
            attachment_row("PDF23456", "paper.pdf", "application/pdf"),
        )
    assert exc_info.value.problem.code == ErrorCode.ATTACHMENT_PATH_ESCAPE
    assert "symlink loop detail" not in exc_info.value.problem.message


def test_root_value_error_never_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"

    def fail_root(self: Path, strict: bool = False) -> Path:
        raise ValueError("malformed root detail")

    monkeypatch.setattr(Path, "resolve", fail_root)
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            storage, attachment_row("PDF23456", "paper.pdf", "application/pdf")
        )
    assert exc_info.value.problem.code == ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE


def test_file_replacement_during_validation_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    path = write_pdf(storage, "PDF23456", "paper.pdf")
    resolved_path = path.resolve()
    original_stat = os.stat
    replaced = False

    def replace_before_post_open_stat(target, *args, **kwargs):
        nonlocal replaced
        if (
            Path(target) == resolved_path
            and kwargs.get("follow_symlinks") is False
            and not replaced
        ):
            replaced = True
            path.unlink()
            path.write_bytes(b"%PDF-replacement\n")
        return original_stat(target, *args, **kwargs)

    monkeypatch.setattr(os, "stat", replace_before_post_open_stat)
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(
            storage, attachment_row("PDF23456", "paper.pdf", "application/pdf")
        )
    assert exc_info.value.problem.code == ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE
