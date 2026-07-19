import os
from pathlib import Path

import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.vault.paths import item_directory, validate_item_key, validate_output_root


@pytest.mark.parametrize(
    "item_key",
    [
        "",
        ".",
        "..",
        "../x",
        "ABCD/234",
        r"ABCD\234",
        "C:ABCD23",
        "C:\\ABCD23",
        "/ABCD2345",
        "abcd2345",
        "ABCD1234",
        "ABCD234",
        "ABCD23456",
    ],
)
def test_validate_item_key_rejects_unsafe_or_non_zotero_keys(item_key: str) -> None:
    with pytest.raises(PipelineError) as exc_info:
        validate_item_key(item_key)
    assert exc_info.value.problem.code == ErrorCode.INVALID_REQUEST


def test_item_directory_is_exact_child_of_items_root(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    assert item_directory(validate_output_root(vault), "ABCD2345") == vault / "_items" / "ABCD2345"


def test_validate_output_root_rejects_missing_vault(tmp_path: Path) -> None:
    with pytest.raises(PipelineError) as exc_info:
        validate_output_root(tmp_path / "missing")
    assert exc_info.value.problem.code == ErrorCode.VAULT_NOT_ACCESSIBLE


def test_validate_output_root_rejects_file(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.write_text("not a directory", encoding="utf-8")
    with pytest.raises(PipelineError) as exc_info:
        validate_output_root(vault)
    assert exc_info.value.problem.code == ErrorCode.VAULT_NOT_ACCESSIBLE


def test_item_directory_rejects_items_symlink(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    vault.mkdir()
    outside.mkdir()
    try:
        (vault / "_items").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    with pytest.raises(PipelineError) as exc_info:
        item_directory(validate_output_root(vault), "ABCD2345")
    assert exc_info.value.problem.code == ErrorCode.PATH_OUTSIDE_VAULT


def test_item_directory_rejects_vault_symlink(tmp_path: Path) -> None:
    actual = tmp_path / "actual"
    alias = tmp_path / "alias"
    actual.mkdir()
    try:
        alias.symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    with pytest.raises(PipelineError) as exc_info:
        validate_output_root(alias)
    assert exc_info.value.problem.code == ErrorCode.PATH_OUTSIDE_VAULT


def test_item_directory_rejects_reparse_point_flag(tmp_path: Path, mocker) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    items = vault / "_items"
    items.mkdir()
    real_lstat = Path.lstat

    def flagged(path: Path):
        result = real_lstat(path)
        if path == items:
            return mocker.Mock(st_mode=result.st_mode, st_file_attributes=0x400)
        return result

    mocker.patch.object(Path, "lstat", autospec=True, side_effect=flagged)
    with pytest.raises(PipelineError) as exc_info:
        item_directory(validate_output_root(vault), "ABCD2345")
    assert exc_info.value.problem.code == ErrorCode.PATH_OUTSIDE_VAULT


def test_validate_output_root_rejects_unwritable_root(tmp_path: Path, mocker) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    mocker.patch("literature_pipeline.vault.paths.os.access", return_value=False)
    with pytest.raises(PipelineError) as exc_info:
        validate_output_root(vault)
    assert exc_info.value.problem.code == ErrorCode.OUTPUT_ROOT_NOT_WRITABLE
    assert os.W_OK
