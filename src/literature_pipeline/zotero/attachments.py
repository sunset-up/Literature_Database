import os
import stat
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from unicodedata import normalize

from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
    WarningProblem,
)
from literature_pipeline.domain.models import (
    AttachmentCandidate,
    ResolvedAttachment,
    SelectedAttachment,
    SelectionReason,
    SourceFileIdentity,
)

_FULL_TEXT_HINTS = ("publisher version", "full text")
_SUPPLEMENTARY_HINTS = (
    "supplementary",
    "supporting information",
    "appendix",
    "附件",
    "补充材料",
)


def _problem(
    code: ErrorCode,
    message: str,
    suggestion: str,
    *,
    retryable: bool,
) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=code,
            message=message,
            suggestion=suggestion,
            retryable=retryable,
        )
    )


def _normalized_title(candidate: AttachmentCandidate) -> str:
    return normalize("NFC", candidate.title or "").casefold()


def candidate_sort_key(
    candidate: AttachmentCandidate,
) -> tuple[bool, bool, bool, str, str]:
    """Return the frozen, deterministic candidate ranking key."""

    title = _normalized_title(candidate)
    preferred_full_text = any(hint in title for hint in _FULL_TEXT_HINTS)
    supplementary = any(hint in title for hint in _SUPPLEMENTARY_HINTS)
    return (
        not candidate.is_primary_full_text,
        not preferred_full_text,
        supplementary,
        title,
        candidate.attachment_key,
    )


def discover_all_pdf_candidates(
    rows: Iterable[AttachmentCandidate],
) -> tuple[AttachmentCandidate, ...]:
    candidates = (
        row
        for row in rows
        if _normalized_mime(row.content_type) == "application/pdf"
        or (
            row.stored_filename is not None
            and Path(row.stored_filename).suffix.casefold() == ".pdf"
        )
    )
    return tuple(sorted(candidates, key=candidate_sort_key))


def choose_default(
    candidates: Iterable[AttachmentCandidate],
) -> AttachmentCandidate | None:
    stored = (candidate for candidate in candidates if candidate.attachment_kind == "stored")
    return min(stored, key=candidate_sort_key, default=None)


def derive_selection_reason(
    candidates: Iterable[AttachmentCandidate],
    selected: AttachmentCandidate,
    *,
    explicit_override: bool = False,
) -> SelectionReason:
    """Derive a stable public reason while keeping selection context explicit."""

    candidate_tuple = tuple(candidates)
    stored = tuple(row for row in candidate_tuple if row.attachment_kind == "stored")
    if selected.attachment_kind != "stored" or selected not in stored:
        raise _problem(
            ErrorCode.INVALID_REQUEST,
            "Selected attachment is not a stored candidate in this selection set.",
            "Refresh the attachment candidates and select again.",
            retryable=False,
        )
    if explicit_override:
        return "explicit_attachment_override"
    if choose_default(candidate_tuple) != selected:
        raise _problem(
            ErrorCode.INVALID_REQUEST,
            "Selected attachment is not the default candidate.",
            "Refresh the attachment candidates and select again.",
            retryable=False,
        )
    title = _normalized_title(selected)
    if selected.is_primary_full_text or any(hint in title for hint in _FULL_TEXT_HINTS):
        return "preferred_full_text_pdf"
    if len(stored) == 1:
        return "only_stored_pdf"
    return "deterministic_pdf_ranking"


def _validate_leaf(value: str, code: ErrorCode) -> None:
    try:
        windows = PureWindowsPath(value)
        posix = PurePosixPath(value)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise _problem(
            code,
            "Stored attachment path is invalid.",
            "Repair the attachment in Zotero storage.",
            retryable=False,
        ) from exc
    if (
        value in {"", ".", ".."}
        or "/" in value
        or "\\" in value
        or windows.drive
        or windows.is_absolute()
        or posix.is_absolute()
    ):
        raise _problem(
            code,
            "Stored attachment path contains a path component.",
            "Repair the attachment in Zotero storage.",
            retryable=False,
        )


def _not_accessible() -> PipelineError:
    return _problem(
        ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE,
        "Stored PDF is not accessible.",
        "Verify Zotero attachment storage and permissions, then retry.",
        retryable=True,
    )


def _path_escape(message: str) -> PipelineError:
    return _problem(
        ErrorCode.ATTACHMENT_PATH_ESCAPE,
        message,
        "Repair the attachment in Zotero storage.",
        retryable=False,
    )


def _resolve_storage_root(storage_root: Path) -> Path:
    try:
        return storage_root.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise _not_accessible() from exc


def _normalized_mime(value: str | None) -> str:
    if value is None:
        return ""
    return value.split(";", 1)[0].strip().casefold()


def _file_identity(value: os.stat_result) -> SourceFileIdentity:
    return SourceFileIdentity(
        device=value.st_dev,
        inode=value.st_ino,
        size=value.st_size,
        mtime_ns=value.st_mtime_ns,
    )


def _open_validated_pdf(candidate: Path, attachment_dir: Path) -> tuple[bytes, SourceFileIdentity]:
    flags = os.O_RDONLY
    flags |= getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor: int | None = None
    try:
        descriptor = os.open(candidate, flags)
        handle_stat = os.fstat(descriptor)
        signature = os.read(descriptor, 5)
        path_stat = os.stat(candidate, follow_symlinks=False)
        if stat.S_ISLNK(path_stat.st_mode):
            raise _path_escape("Attachment file became a symbolic link during validation.")
        resolved_after = candidate.resolve(strict=True)
        if resolved_after != candidate or not resolved_after.is_relative_to(attachment_dir):
            raise _path_escape("Attachment file changed location during validation.")
        handle_identity = _file_identity(handle_stat)
        if _file_identity(path_stat) != handle_identity:
            raise _not_accessible()
        return signature, handle_identity
    except PipelineError:
        raise
    except RuntimeError as exc:
        raise _path_escape("Stored attachment path cannot be resolved safely.") from exc
    except (OSError, ValueError) as exc:
        raise _not_accessible() from exc
    finally:
        if descriptor is not None:
            with suppress(OSError):
                os.close(descriptor)


def _resolve_contained(path: Path, parent: Path, *, directory: bool) -> Path:
    try:
        resolved = path.resolve(strict=True)
    except RuntimeError as exc:
        raise _path_escape("Stored attachment path cannot be resolved safely.") from exc
    except (OSError, ValueError) as exc:
        raise _not_accessible() from exc
    try:
        contained = resolved.is_relative_to(parent)
    except (OSError, RuntimeError, ValueError) as exc:
        raise _path_escape("Stored attachment path cannot be checked safely.") from exc
    if not contained:
        subject = "directory" if directory else "file"
        raise _path_escape(f"Attachment {subject} escapes Zotero storage.")
    return resolved


def validate_selected_candidate(
    storage_root: Path,
    selected: AttachmentCandidate,
    *,
    selection_candidates: Iterable[AttachmentCandidate],
    explicit_override: bool = False,
    expected_parent_item_key: str | None = None,
) -> ResolvedAttachment:
    """Validate an explicitly/default selected candidate at the filesystem boundary."""

    if explicit_override and expected_parent_item_key is None:
        raise _problem(
            ErrorCode.INVALID_REQUEST,
            "Explicit attachment overrides require the requested parent item.",
            "Retry the override with its requested Zotero item key.",
            retryable=False,
        )
    if (
        expected_parent_item_key is not None
        and selected.parent_item_key != expected_parent_item_key
    ):
        raise _problem(
            ErrorCode.INVALID_REQUEST,
            "Selected attachment does not belong to the requested Zotero item.",
            "Select a direct attachment of the requested item.",
            retryable=False,
        )
    if selected.attachment_kind != "stored":
        raise _problem(
            ErrorCode.UNSUPPORTED_ATTACHMENT_TYPE,
            "Linked PDFs cannot be converted in Phase 1.",
            "Store the PDF in Zotero and select the stored attachment.",
            retryable=False,
        )
    if not selected.accessible:
        raise _not_accessible()
    if selected.stored_filename is None:
        raise _problem(
            ErrorCode.INVALID_STORED_ATTACHMENT_PATH,
            "Stored attachment has no filename.",
            "Repair the attachment in Zotero storage.",
            retryable=False,
        )

    _validate_leaf(selected.attachment_key, ErrorCode.INVALID_ATTACHMENT_KEY)
    _validate_leaf(selected.stored_filename, ErrorCode.INVALID_STORED_ATTACHMENT_PATH)
    candidates = tuple(selection_candidates)
    selection_reason = derive_selection_reason(
        candidates, selected, explicit_override=explicit_override
    )
    mime_pdf = _normalized_mime(selected.content_type) == "application/pdf"
    extension_pdf = Path(selected.stored_filename).suffix.casefold() == ".pdf"
    if not (mime_pdf or extension_pdf):
        raise _problem(
            ErrorCode.UNSUPPORTED_ATTACHMENT_TYPE,
            "Attachment was not discovered as a PDF candidate.",
            "Select a stored attachment with PDF MIME or a .pdf extension.",
            retryable=False,
        )

    root = _resolve_storage_root(storage_root)
    attachment_dir = _resolve_contained(
        root / selected.attachment_key, root, directory=True
    )
    candidate = _resolve_contained(
        attachment_dir / selected.stored_filename,
        attachment_dir,
        directory=False,
    )
    signature, source_identity = _open_validated_pdf(candidate, attachment_dir)
    if signature != b"%PDF-":
        raise _problem(
            ErrorCode.PDF_SIGNATURE_INVALID,
            "Selected attachment does not begin with %PDF-.",
            "Select a valid PDF attachment.",
            retryable=False,
        )

    warnings: tuple[WarningProblem, ...] = ()
    if mime_pdf != extension_pdf:
        warnings = (
            WarningProblem(
                code=WarningCode.PDF_METADATA_MISMATCH,
                message="PDF MIME and extension metadata differ.",
                suggestion="Correct the attachment metadata in Zotero.",
                retryable=False,
            ),
        )
    attachment = SelectedAttachment(
        **selected.model_dump(),
        source_path=candidate,
        source_identity=source_identity,
        selection_reason=selection_reason,
    )
    return ResolvedAttachment(attachment=attachment, warnings=warnings)
