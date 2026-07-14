from __future__ import annotations

import hashlib
import os
from contextlib import suppress
from pathlib import Path

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.domain.models import SelectedAttachment, SourceFileIdentity, SourceSnapshot


def _not_accessible(message: str) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE,
            message=message,
            suggestion="Wait for Zotero synchronization to finish and retry.",
            retryable=True,
        )
    )


def _invalid_pdf() -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=ErrorCode.PDF_SIGNATURE_INVALID,
            message="Source attachment does not begin with %PDF-.",
            suggestion="Select a valid PDF attachment in Zotero.",
            retryable=False,
        )
    )


def stat_identity(path: Path) -> SourceFileIdentity:
    try:
        value = os.stat(path, follow_symlinks=False)
        return SourceFileIdentity(
            device=value.st_dev,
            inode=value.st_ino,
            size=value.st_size,
            mtime_ns=value.st_mtime_ns,
        )
    except (OSError, ValueError) as exc:
        raise _not_accessible("Source PDF is not accessible.") from exc


def _handle_identity(descriptor: int) -> SourceFileIdentity:
    value = os.fstat(descriptor)
    return SourceFileIdentity(
        device=value.st_dev,
        inode=value.st_ino,
        size=value.st_size,
        mtime_ns=value.st_mtime_ns,
    )


def _sha256_handle(descriptor: int) -> str:
    digest = hashlib.sha256()
    signature = os.read(descriptor, 5)
    if signature != b"%PDF-":
        raise _invalid_pdf()
    digest.update(signature)
    while chunk := os.read(descriptor, 1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def _same_file_core(left: SourceFileIdentity, right: SourceFileIdentity) -> bool:
    return (left.device, left.inode) == (right.device, right.inode)


def snapshot_source_pdf(
    path: Path,
    expected: SourceFileIdentity | SelectedAttachment,
) -> SourceSnapshot:
    expected_identity = (
        expected.source_identity if isinstance(expected, SelectedAttachment) else expected
    )
    source_path = expected.source_path if isinstance(expected, SelectedAttachment) else path
    if source_path != path:
        raise _not_accessible("Source PDF path differs from the validated attachment.")
    initial_identity = expected_identity
    retry_identity = expected_identity
    for attempt in range(2):
        descriptor: int | None = None
        try:
            path_before = stat_identity(path)
            if not _same_file_core(path_before, initial_identity):
                raise _not_accessible("Source PDF was replaced after attachment validation.")
            if attempt == 0 and path_before != initial_identity:
                raise _not_accessible("Source PDF changed after attachment validation.")
            if attempt == 1 and path_before != retry_identity:
                break
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            handle_before = _handle_identity(descriptor)
            if not _same_file_core(handle_before, initial_identity):
                raise _not_accessible("Source PDF was replaced while it was being opened.")
            if handle_before != path_before:
                current = stat_identity(path)
                if not _same_file_core(current, initial_identity):
                    raise _not_accessible("Source PDF was replaced while it was being opened.")
                if attempt == 0 and handle_before == current:
                    retry_identity = current
                    continue
                break
            digest = _sha256_handle(descriptor)
            handle_after = _handle_identity(descriptor)
            path_after = stat_identity(path)
            if not (
                _same_file_core(handle_after, initial_identity)
                and _same_file_core(path_after, initial_identity)
            ):
                raise _not_accessible("Source PDF was replaced while it was being read.")
            if handle_before == handle_after == path_after:
                return SourceSnapshot(
                    size=handle_after.size,
                    mtime_ns=handle_after.mtime_ns,
                    sha256=digest,
                )
            if attempt == 0 and handle_after == path_after:
                retry_identity = path_after
                continue
            break
        except PipelineError:
            raise
        except OSError as exc:
            raise _not_accessible("Source PDF is not accessible.") from exc
        finally:
            if descriptor is not None:
                with suppress(OSError):
                    os.close(descriptor)
    raise _not_accessible("Source PDF changed while it was being read.")
