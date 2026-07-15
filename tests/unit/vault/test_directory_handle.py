from pathlib import Path

import pytest

from literature_pipeline.vault._directory_handle import ParentDirectoryHandle


def test_mkdir_child_stays_bound_to_open_parent_after_path_swap(tmp_path: Path) -> None:
    parent = tmp_path / "_items"
    displaced = tmp_path / "_items-displaced"
    parent.mkdir()

    with ParentDirectoryHandle.open(parent) as handle:
        parent.replace(displaced)
        parent.mkdir()
        with handle.mkdir_child("ABCD2345", exist_ok=False):
            pass

    assert (displaced / "ABCD2345").is_dir()
    assert not (parent / "ABCD2345").exists()


def test_atomic_replace_stays_bound_to_open_parent_after_path_swap(tmp_path: Path) -> None:
    item = tmp_path / "ABCD2345"
    displaced = tmp_path / "ABCD2345-displaced"
    item.mkdir()
    (item / ".transaction.json").write_bytes(b"old")

    with ParentDirectoryHandle.open(item) as handle:
        item.replace(displaced)
        item.mkdir()
        (item / ".transaction.json").write_bytes(b"redirected")
        handle.atomic_replace_bytes(".transaction.json", b"validated")

    assert (displaced / ".transaction.json").read_bytes() == b"validated"
    assert (item / ".transaction.json").read_bytes() == b"redirected"


def test_staging_mkdir_stays_bound_to_open_item_after_path_swap(tmp_path: Path) -> None:
    item = tmp_path / "ABCD2345"
    displaced = tmp_path / "ABCD2345-displaced"
    item.mkdir()

    with ParentDirectoryHandle.open(item) as handle:
        item.replace(displaced)
        item.mkdir()
        with handle.mkdir_child(".staging-r1", exist_ok=False):
            pass

    assert (displaced / ".staging-r1").is_dir()
    assert not (item / ".staging-r1").exists()


def test_initial_install_never_replaces_concurrent_journal_and_cleans_temp(
    tmp_path: Path,
) -> None:
    item = tmp_path / "ABCD2345"
    item.mkdir()
    journal = item / ".transaction.json"
    journal.write_bytes(b"concurrent")

    with ParentDirectoryHandle.open(item) as handle, pytest.raises(OSError):
        handle.atomic_replace_bytes(journal.name, b"new", replace=False)

    assert journal.read_bytes() == b"concurrent"
    assert sorted(path.name for path in item.iterdir()) == [journal.name]


def test_failed_native_replace_removes_temporary_file(tmp_path: Path, mocker) -> None:
    import literature_pipeline.vault._directory_handle as module

    item = tmp_path / "ABCD2345"
    item.mkdir()
    backend_type = getattr(module, "_WindowsDirectoryBackend", None)
    if backend_type is None:
        pytest.skip("Windows native cleanup contract")
    mocker.patch.object(
        backend_type,
        "_rename_relative",
        side_effect=OSError("injected rename failure"),
    )
    with ParentDirectoryHandle.open(item) as handle, pytest.raises(OSError):
        handle.atomic_replace_bytes(".transaction.json", b"new")

    assert list(item.iterdir()) == []


@pytest.mark.parametrize("flag", ["O_DIRECTORY", "O_NOFOLLOW"])
def test_posix_backend_fails_closed_when_required_flag_is_unavailable(
    tmp_path: Path, mocker, flag: str
) -> None:
    import literature_pipeline.vault._directory_handle as module

    mocker.patch.object(module.os, flag, 0, create=True)
    with pytest.raises(OSError) as exc_info:
        module._PosixDirectoryBackend.open(tmp_path)
    assert exc_info.value.errno == module.errno.ENOTSUP


def test_native_double_failure_preserves_rename_error_and_still_closes_handle(
    tmp_path: Path, mocker
) -> None:
    import literature_pipeline.vault._directory_handle as module

    item = tmp_path / "ABCD2345"
    item.mkdir()
    backend_type = getattr(module, "_WindowsDirectoryBackend", None)
    if backend_type is None:
        pytest.skip("Windows native cleanup contract")
    primary = OSError("primary rename failure")
    cleanup = OSError("secondary cleanup failure")
    mocker.patch.object(backend_type, "_rename_relative", side_effect=primary)
    mocker.patch.object(backend_type, "_delete_on_close", side_effect=cleanup)
    real_close = module._kernel32.CloseHandle
    close = mocker.patch.object(module._kernel32, "CloseHandle", wraps=real_close)

    with ParentDirectoryHandle.open(item) as handle:
        calls_before = close.call_count
        with pytest.raises(OSError) as exc_info:
            handle.atomic_replace_bytes(".transaction.json", b"new")
        assert exc_info.value is primary
        assert close.call_count > calls_before
        assert any("secondary cleanup failure" in note for note in exc_info.value.__notes__)
