from __future__ import annotations

import os
import re
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError

_ITEM_KEY = re.compile(r"^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$")
_REPARSE_POINT = 0x400


def _error(code: ErrorCode, message: str, suggestion: str, *, retryable: bool) -> PipelineError:
    return PipelineError(
        ErrorProblem(
            code=code,
            message=message,
            suggestion=suggestion,
            retryable=retryable,
        )
    )


def _is_link_or_reparse(path: Path) -> bool:
    value = path.lstat()
    attributes = getattr(value, "st_file_attributes", 0)
    return stat.S_ISLNK(value.st_mode) or bool(attributes & _REPARSE_POINT)


def _reject_existing_reparse(path: Path) -> None:
    try:
        if os.path.lexists(path) and _is_link_or_reparse(path):
            raise _error(
                ErrorCode.PATH_OUTSIDE_VAULT,
                "Vault output path contains a symbolic link or reparse point.",
                "Use a physical directory inside the selected Vault.",
                retryable=False,
            )
    except PipelineError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise _error(
            ErrorCode.PATH_OUTSIDE_VAULT,
            "Vault output path could not be inspected safely.",
            "Check the Vault path and filesystem permissions.",
            retryable=False,
        ) from exc


def validate_item_key(item_key: str) -> str:
    try:
        windows = PureWindowsPath(item_key)
        posix = PurePosixPath(item_key)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise _error(
            ErrorCode.INVALID_REQUEST,
            "Zotero item key is invalid.",
            "Provide an eight-character Zotero item key.",
            retryable=False,
        ) from exc
    if (
        not _ITEM_KEY.fullmatch(item_key)
        or item_key in {".", ".."}
        or "/" in item_key
        or "\\" in item_key
        or bool(windows.drive)
        or windows.is_absolute()
        or posix.is_absolute()
    ):
        raise _error(
            ErrorCode.INVALID_REQUEST,
            "Zotero item key is not a safe leaf name.",
            "Provide an eight-character Zotero item key.",
            retryable=False,
        )
    return item_key


def validate_output_root(vault: Path) -> Path:
    lexical = vault.absolute()
    try:
        if not lexical.is_dir():
            raise _error(
                ErrorCode.VAULT_NOT_ACCESSIBLE,
                "Vault is not an accessible directory.",
                "Select an existing writable Vault directory.",
                retryable=True,
            )
        for candidate in (lexical, *lexical.parents):
            _reject_existing_reparse(candidate)
        resolved = lexical.resolve(strict=True)
        if resolved != lexical:
            raise _error(
                ErrorCode.PATH_OUTSIDE_VAULT,
                "Vault path resolves through an alias or link.",
                "Use the physical Vault path.",
                retryable=False,
            )
        if not os.access(resolved, os.W_OK):
            raise _error(
                ErrorCode.OUTPUT_ROOT_NOT_WRITABLE,
                "Vault output root is not writable.",
                "Grant write permission to the Vault and retry.",
                retryable=True,
            )
        return resolved
    except PipelineError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise _error(
            ErrorCode.VAULT_NOT_ACCESSIBLE,
            "Vault could not be resolved safely.",
            "Check the Vault path and filesystem permissions.",
            retryable=True,
        ) from exc


def item_directory(vault: Path, item_key: str) -> Path:
    key = validate_item_key(item_key)
    root = validate_output_root(vault)
    items = root / "_items"
    item = items / key
    _reject_existing_reparse(items)
    _reject_existing_reparse(item)
    try:
        if items.exists():
            resolved_items = items.resolve(strict=True)
            if resolved_items.parent != root:
                raise _error(
                    ErrorCode.PATH_OUTSIDE_VAULT,
                    "Item namespace escapes the Vault.",
                    "Repair the Vault _items directory.",
                    retryable=False,
                )
        if item.exists():
            resolved_item = item.resolve(strict=True)
            expected_parent = items.resolve(strict=True)
            if resolved_item.parent != expected_parent:
                raise _error(
                    ErrorCode.PATH_OUTSIDE_VAULT,
                    "Item root escapes the Vault item namespace.",
                    "Repair the item directory before retrying.",
                    retryable=False,
                )
    except PipelineError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise _error(
            ErrorCode.PATH_OUTSIDE_VAULT,
            "Item output path could not be resolved safely.",
            "Repair the Vault item namespace before retrying.",
            retryable=False,
        ) from exc
    return item
