from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO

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


def _sha256_and_copy_handle(descriptor: int, destination: BinaryIO) -> str:
    digest = hashlib.sha256()
    signature = os.read(descriptor, 5)
    if signature != b"%PDF-":
        raise _invalid_pdf()
    digest.update(signature)
    destination.write(signature)
    while chunk := os.read(descriptor, 1024 * 1024):
        digest.update(chunk)
        destination.write(chunk)
    destination.flush()
    os.fsync(destination.fileno())
    return digest.hexdigest()


def _validate_stable_copy(path: Path) -> Path:
    target = path.absolute()
    if target.name != "source.pdf":
        raise ValueError("stable copy must use the fixed source.pdf name")
    try:
        parent = target.parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("stable copy workdir must already exist") from exc
    if parent != target.parent:
        raise ValueError("stable copy must be directly inside its canonical workdir")
    if os.path.lexists(target):
        value = target.lstat()
        attributes = getattr(value, "st_file_attributes", 0)
        if stat.S_ISLNK(value.st_mode) or bool(attributes & 0x400):
            raise ValueError("stable copy target must not be a link or reparse point")
    return target


def _same_file_core(left: SourceFileIdentity, right: SourceFileIdentity) -> bool:
    return (left.device, left.inode) == (right.device, right.inode)


def snapshot_source_pdf(
    path: Path,
    expected: SourceFileIdentity | SelectedAttachment,
    *,
    stable_copy: Path | None = None,
) -> SourceSnapshot:
    expected_identity = (
        expected.source_identity if isinstance(expected, SelectedAttachment) else expected
    )
    source_path = expected.source_path if isinstance(expected, SelectedAttachment) else path
    if source_path != path:
        raise _not_accessible("Source PDF path differs from the validated attachment.")
    copy_target = _validate_stable_copy(stable_copy) if stable_copy is not None else None
    if copy_target is not None and copy_target == path.absolute():
        raise ValueError("stable copy must differ from the source PDF")
    initial_identity = expected_identity
    retry_identity = expected_identity
    for attempt in range(2):
        descriptor: int | None = None
        copy_stream: BinaryIO | None = None
        temporary_copy: Path | None = None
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
            if copy_target is None:
                digest = _sha256_handle(descriptor)
            else:
                copy_descriptor, temporary_name = tempfile.mkstemp(
                    dir=copy_target.parent, prefix=".source.", suffix=".tmp"
                )
                temporary_copy = Path(temporary_name)
                copy_stream = os.fdopen(copy_descriptor, "wb")
                digest = _sha256_and_copy_handle(descriptor, copy_stream)
                copy_stream.close()
                copy_stream = None
            handle_after = _handle_identity(descriptor)
            path_after = stat_identity(path)
            if not (
                _same_file_core(handle_after, initial_identity)
                and _same_file_core(path_after, initial_identity)
            ):
                raise _not_accessible("Source PDF was replaced while it was being read.")
            if handle_before == handle_after == path_after:
                if copy_target is not None:
                    assert temporary_copy is not None
                    os.replace(temporary_copy, copy_target)
                    temporary_copy = None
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
            if copy_stream is not None:
                with suppress(OSError):
                    copy_stream.close()
            if temporary_copy is not None:
                with suppress(OSError):
                    temporary_copy.unlink()
            if descriptor is not None:
                with suppress(OSError):
                    os.close(descriptor)
    raise _not_accessible("Source PDF changed while it was being read.")
