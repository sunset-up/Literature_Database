import os
import struct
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


@pytest.mark.skipif(os.name != "nt", reason="Windows native directory enumeration")
def test_windows_list_names_never_falls_back_to_path_enumeration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = tmp_path / "item"
    item.mkdir()
    (item / "b.txt").write_bytes(b"b")
    (item / "a.txt").write_bytes(b"a")

    def reject_path_fallback(*_args: object, **_kwargs: object) -> list[str]:
        raise AssertionError("pathname enumeration is forbidden")

    monkeypatch.setattr(os, "listdir", reject_path_fallback)
    with ParentDirectoryHandle.open(item) as handle:
        assert handle.list_names() == ("a.txt", "b.txt")


@pytest.mark.skipif(os.name != "nt", reason="Windows native directory enumeration")
def test_windows_list_names_remains_bound_after_directory_path_replacement(
    tmp_path: Path,
) -> None:
    item = tmp_path / "item"
    displaced = tmp_path / "item-displaced"
    item.mkdir()
    (item / "inside.txt").write_bytes(b"inside")
    with ParentDirectoryHandle.open(item) as handle:
        try:
            item.replace(displaced)
        except PermissionError as exc:
            pytest.skip(f"directory replacement privilege unavailable: {exc}")
        item.mkdir()
        (item / "outside.txt").write_bytes(b"outside")
        assert handle.list_names() == ("inside.txt",)


@pytest.mark.skipif(os.name != "nt", reason="Windows native parser contract")
def test_file_names_information_parser_filters_dots_and_reads_chained_entries() -> None:
    import literature_pipeline.vault._directory_handle as module

    def entry(name: str, next_offset: int) -> bytes:
        encoded = name.encode("utf-16-le")
        value = struct.pack("<III", next_offset, 0, len(encoded)) + encoded
        return value if next_offset == 0 else value.ljust(next_offset, b"\x00")

    first = entry(".", 16)
    second = entry("..", 16)
    third = entry("z.txt", 0)
    payload = first + second + third
    assert module._parse_file_names_information(payload, len(payload)) == ("z.txt",)


@pytest.mark.skipif(os.name != "nt", reason="Windows native parser contract")
@pytest.mark.parametrize(
    "payload",
    [
        b"\x00" * 11,
        struct.pack("<III", 0, 0, 3) + b"abc",
        struct.pack("<III", 100, 0, 2) + b"a\x00",
        struct.pack("<III", 0, 0, 2) + b"a\x00TRAIL",
    ],
)
def test_file_names_information_parser_rejects_malformed_buffers(payload: bytes) -> None:
    import literature_pipeline.vault._directory_handle as module

    with pytest.raises(OSError):
        module._parse_file_names_information(payload, len(payload))


@pytest.mark.skipif(os.name != "nt", reason="Windows native error mapping")
def test_windows_list_names_maps_unexpected_ntstatus(tmp_path: Path, mocker) -> None:
    import literature_pipeline.vault._directory_handle as module

    item = tmp_path / "item"
    item.mkdir()
    mocker.patch.object(module._ntdll, "NtQueryDirectoryFile", return_value=-1073741790)
    with ParentDirectoryHandle.open(item) as handle, pytest.raises(OSError) as exc_info:
        handle.list_names()
    assert "directory enumeration failed" in str(exc_info.value)
