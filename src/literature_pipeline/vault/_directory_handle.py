from __future__ import annotations

import errno
import os
import secrets
import stat
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path, PurePath


def _validate_leaf(name: str) -> None:
    if (
        not name
        or name in {".", ".."}
        or PurePath(name).name != name
        or "/" in name
        or "\\" in name
    ):
        raise ValueError("handle-relative name must be a safe leaf")


def _required_posix_flag(name: str) -> int:
    value = getattr(os, name, None)
    if not isinstance(value, int) or value == 0:
        raise OSError(errno.ENOTSUP, f"required POSIX capability {name} is unavailable")
    return value


def _parse_file_names_information(payload: bytes, used: int) -> tuple[str, ...]:
    """Parse a FILE_NAMES_INFORMATION chain without reading beyond IoStatus.Information."""
    if used < 0 or used > len(payload):
        raise OSError(errno.EINVAL, "directory enumeration returned an invalid byte count")
    if used == 0:
        return ()
    names: list[str] = []
    offset = 0
    while True:
        if offset + 12 > used:
            raise OSError(errno.EINVAL, "directory enumeration entry is truncated")
        next_offset = int.from_bytes(payload[offset : offset + 4], "little")
        name_length = int.from_bytes(payload[offset + 8 : offset + 12], "little")
        name_start = offset + 12
        name_end = name_start + name_length
        if name_length == 0 or name_length % 2 or name_end > used:
            raise OSError(errno.EINVAL, "directory enumeration name is invalid")
        try:
            name = payload[name_start:name_end].decode("utf-16-le")
        except UnicodeError as exc:
            raise OSError(errno.EINVAL, "directory enumeration name is invalid") from exc
        if name not in {".", ".."}:
            _validate_leaf(name)
            names.append(name)
        if next_offset == 0:
            if name_end != used:
                raise OSError(errno.EINVAL, "directory enumeration has trailing data")
            break
        minimum_offset = 12 + name_length
        if next_offset < minimum_offset or next_offset % 4 or offset + next_offset >= used:
            raise OSError(errno.EINVAL, "directory enumeration chain is invalid")
        offset += next_offset
    return tuple(names)


class _DirectoryBackend(ABC):
    @abstractmethod
    def mkdir_child(self, name: str, *, exist_ok: bool) -> _DirectoryBackend: ...

    @abstractmethod
    def open_child(self, name: str) -> _DirectoryBackend: ...

    @abstractmethod
    def atomic_replace_bytes(
        self,
        name: str,
        payload: bytes,
        *,
        replace: bool,
        pre_publish: Callable[[], None] | None,
    ) -> None: ...

    @abstractmethod
    def read_bytes(self, name: str) -> bytes: ...

    @abstractmethod
    def read_bytes_with_identity(self, name: str) -> tuple[bytes, tuple[int, ...]]: ...

    @abstractmethod
    def child_identity(self, name: str) -> tuple[int, ...]: ...

    @abstractmethod
    def list_names(self) -> tuple[str, ...]: ...

    @abstractmethod
    def rename_child(self, source: str, destination: str) -> None: ...

    @abstractmethod
    def remove_tree(self, name: str) -> None: ...

    @abstractmethod
    def remove_tree_if_identity(self, name: str, expected: tuple[int, ...]) -> None: ...

    @abstractmethod
    def remove_file(self, name: str) -> None: ...

    @abstractmethod
    def remove_file_if_identity(self, name: str, expected: tuple[int, ...]) -> None: ...

    @abstractmethod
    def identity(self) -> tuple[int, int]: ...

    @abstractmethod
    def close(self) -> None: ...


class _PosixDirectoryBackend(_DirectoryBackend):
    def __init__(self, descriptor: int) -> None:
        self._descriptor = descriptor

    @classmethod
    def open(cls, path: Path) -> _PosixDirectoryBackend:
        flags = (
            os.O_RDONLY | _required_posix_flag("O_DIRECTORY") | _required_posix_flag("O_NOFOLLOW")
        )
        return cls(os.open(path, flags))

    def mkdir_child(self, name: str, *, exist_ok: bool) -> _PosixDirectoryBackend:
        try:
            os.mkdir(name, dir_fd=self._descriptor)
        except FileExistsError:
            if not exist_ok:
                raise
        flags = (
            os.O_RDONLY | _required_posix_flag("O_DIRECTORY") | _required_posix_flag("O_NOFOLLOW")
        )
        return _PosixDirectoryBackend(os.open(name, flags, dir_fd=self._descriptor))

    def open_child(self, name: str) -> _PosixDirectoryBackend:
        flags = (
            os.O_RDONLY | _required_posix_flag("O_DIRECTORY") | _required_posix_flag("O_NOFOLLOW")
        )
        return _PosixDirectoryBackend(os.open(name, flags, dir_fd=self._descriptor))

    def atomic_replace_bytes(
        self,
        name: str,
        payload: bytes,
        *,
        replace: bool,
        pre_publish: Callable[[], None] | None,
    ) -> None:
        temporary = f".{name}.{secrets.token_hex(8)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _required_posix_flag("O_NOFOLLOW")
        descriptor: int | None = None
        try:
            descriptor = os.open(temporary, flags, 0o600, dir_fd=self._descriptor)
            view = memoryview(payload)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = None
            if pre_publish is not None:
                pre_publish()
            if replace:
                os.replace(
                    temporary,
                    name,
                    src_dir_fd=self._descriptor,
                    dst_dir_fd=self._descriptor,
                )
            else:
                os.link(
                    temporary,
                    name,
                    src_dir_fd=self._descriptor,
                    dst_dir_fd=self._descriptor,
                    follow_symlinks=False,
                )
                os.unlink(temporary, dir_fd=self._descriptor)
            os.fsync(self._descriptor)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=self._descriptor)

    def read_bytes(self, name: str) -> bytes:
        return self.read_bytes_with_identity(name)[0]

    def read_bytes_with_identity(self, name: str) -> tuple[bytes, tuple[int, ...]]:
        flags = os.O_RDONLY | _required_posix_flag("O_NOFOLLOW")
        descriptor = os.open(name, flags, dir_fd=self._descriptor)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise OSError(errno.EINVAL, "handle-relative target is not a regular file")
            chunks: list[bytes] = []
            while chunk := os.read(descriptor, 65536):
                chunks.append(chunk)
            after = os.fstat(descriptor)
            current = os.stat(name, dir_fd=self._descriptor, follow_symlinks=False)

            def identity(value: os.stat_result) -> tuple[int, ...]:
                return (
                    value.st_dev,
                    value.st_ino,
                    value.st_mode,
                    value.st_size,
                    value.st_mtime_ns,
                )

            if identity(before) != identity(after) or identity(after) != identity(current):
                raise OSError(errno.ESTALE, "handle-relative file identity changed")
            return b"".join(chunks), identity(after)
        finally:
            os.close(descriptor)

    def child_identity(self, name: str) -> tuple[int, ...]:
        _validate_leaf(name)
        value = os.stat(name, dir_fd=self._descriptor, follow_symlinks=False)
        if stat.S_ISLNK(value.st_mode):
            raise OSError(errno.ELOOP, "child is a symbolic link")
        return (value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns)

    def list_names(self) -> tuple[str, ...]:
        return tuple(sorted(os.listdir(self._descriptor)))

    def rename_child(self, source: str, destination: str) -> None:
        _validate_leaf(source)
        _validate_leaf(destination)
        os.rename(
            source,
            destination,
            src_dir_fd=self._descriptor,
            dst_dir_fd=self._descriptor,
        )
        os.fsync(self._descriptor)

    def remove_tree(self, name: str) -> None:
        _validate_leaf(name)
        child = self.open_child(name)
        try:
            for entry in child.list_names():
                try:
                    nested = child.open_child(entry)
                except (NotADirectoryError, OSError) as exc:
                    if isinstance(exc, OSError) and exc.errno not in {
                        errno.ENOTDIR,
                        errno.EINVAL,
                    }:
                        raise
                    os.unlink(entry, dir_fd=child._descriptor)
                else:
                    nested.close()
                    child.remove_tree(entry)
        finally:
            child.close()
        os.rmdir(name, dir_fd=self._descriptor)
        os.fsync(self._descriptor)

    def remove_tree_if_identity(self, name: str, expected: tuple[int, ...]) -> None:
        _validate_leaf(name)
        quarantine = f".{name}.{secrets.token_hex(8)}.delete"
        os.rename(name, quarantine, src_dir_fd=self._descriptor, dst_dir_fd=self._descriptor)
        if self.child_identity(quarantine) != expected:
            try:
                self.child_identity(name)
            except FileNotFoundError:
                os.rename(
                    quarantine,
                    name,
                    src_dir_fd=self._descriptor,
                    dst_dir_fd=self._descriptor,
                )
            else:
                changed = OSError(
                    errno.ESTALE,
                    "replacement directory was quarantined while canonical name exists",
                )
                changed.add_note(f"quarantine retained as {quarantine}")
                raise changed
            raise OSError(errno.ESTALE, "directory identity changed before deletion")
        self.remove_tree(quarantine)

    def remove_file(self, name: str) -> None:
        _validate_leaf(name)
        os.unlink(name, dir_fd=self._descriptor)
        os.fsync(self._descriptor)

    def remove_file_if_identity(self, name: str, expected: tuple[int, ...]) -> None:
        _validate_leaf(name)
        quarantine = f".{name}.{secrets.token_hex(8)}.delete"
        os.rename(
            name,
            quarantine,
            src_dir_fd=self._descriptor,
            dst_dir_fd=self._descriptor,
        )
        if self.child_identity(quarantine) != expected:
            try:
                os.stat(name, dir_fd=self._descriptor, follow_symlinks=False)
            except FileNotFoundError:
                try:
                    os.rename(
                        quarantine,
                        name,
                        src_dir_fd=self._descriptor,
                        dst_dir_fd=self._descriptor,
                    )
                except OSError as restore_error:
                    changed = OSError(
                        errno.ESTALE,
                        "mismatched file was quarantined but canonical restoration failed",
                    )
                    changed.add_note(f"quarantine retained as {quarantine}")
                    raise changed from restore_error
            except OSError as inspect_error:
                changed = OSError(
                    errno.ESTALE,
                    "canonical lock could not be checked after quarantine",
                )
                changed.add_note(f"quarantine retained as {quarantine}")
                raise changed from inspect_error
            else:
                changed = OSError(
                    errno.ESTALE,
                    "canonical lock was recreated while mismatched file was quarantined",
                )
                changed.add_note(f"quarantine retained as {quarantine}")
                raise changed
            raise OSError(errno.ESTALE, "file identity changed before deletion")
        os.unlink(quarantine, dir_fd=self._descriptor)
        os.fsync(self._descriptor)

    def identity(self) -> tuple[int, int]:
        value = os.fstat(self._descriptor)
        return (value.st_dev, value.st_ino)

    def close(self) -> None:
        os.close(self._descriptor)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _DELETE = 0x00010000
    _SYNCHRONIZE = 0x00100000
    _FILE_READ_ATTRIBUTES = 0x00000080
    _FILE_READ_DATA = 0x00000001
    _FILE_WRITE_ATTRIBUTES = 0x00000100
    _FILE_WRITE_DATA = 0x00000002
    _FILE_ADD_FILE = 0x00000002
    _FILE_ADD_SUBDIRECTORY = 0x00000004
    _FILE_LIST_DIRECTORY = 0x00000001
    _FILE_SHARE_ALL = 0x7
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x400
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_CREATE = 2
    _FILE_OPEN = 1
    _FILE_OPEN_IF = 3
    _FILE_DIRECTORY_FILE = 0x1
    _FILE_SYNCHRONOUS_IO_NONALERT = 0x20
    _FILE_NON_DIRECTORY_FILE = 0x40
    _FILE_OPEN_REPARSE_POINT = 0x00200000
    _OBJ_CASE_INSENSITIVE = 0x40
    _OBJ_DONT_REPARSE = 0x1000
    _FILE_RENAME_INFORMATION = 10
    _FILE_RENAME_INFORMATION_EX = 65
    _FILE_DISPOSITION_INFORMATION = 13
    _FILE_RENAME_REPLACE_IF_EXISTS = 0x1
    _FILE_RENAME_POSIX_SEMANTICS = 0x2

    class _UnicodeString(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", wintypes.LPWSTR),
        ]

    class _ObjectAttributes(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.ULONG),
            ("RootDirectory", wintypes.HANDLE),
            ("ObjectName", ctypes.POINTER(_UnicodeString)),
            ("Attributes", wintypes.ULONG),
            ("SecurityDescriptor", wintypes.LPVOID),
            ("SecurityQualityOfService", wintypes.LPVOID),
        ]

    class _IoStatusBlock(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _FileRenameInfo(ctypes.Structure):
        _fields_ = [
            ("ReplaceIfExists", ctypes.c_ubyte),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", ctypes.c_wchar * 1),
        ]

    class _FileRenameInfoEx(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", ctypes.c_wchar * 1),
        ]

    class _FileDispositionInfo(ctypes.Structure):
        _fields_ = [("DeleteFile", ctypes.c_ubyte)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleFileInformation),
    ]
    _kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _kernel32.FlushFileBuffers.restype = wintypes.BOOL
    _kernel32.ReOpenFile.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _kernel32.ReOpenFile.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _ntdll.NtCreateFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.ULONG,
        ctypes.POINTER(_ObjectAttributes),
        ctypes.POINTER(_IoStatusBlock),
        wintypes.LPVOID,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.LPVOID,
        wintypes.ULONG,
    ]
    _ntdll.NtCreateFile.restype = wintypes.LONG
    _ntdll.NtSetInformationFile.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_IoStatusBlock),
        wintypes.LPVOID,
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    _ntdll.NtSetInformationFile.restype = wintypes.LONG
    _ntdll.NtQueryDirectoryFile.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.LPVOID,
        ctypes.POINTER(_IoStatusBlock),
        wintypes.LPVOID,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.BOOLEAN,
        wintypes.LPVOID,
        wintypes.BOOLEAN,
    ]
    _ntdll.NtQueryDirectoryFile.restype = wintypes.LONG
    _ntdll.RtlNtStatusToDosError.argtypes = [wintypes.ULONG]
    _ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG

    def _raise_last_error(message: str) -> None:
        raise ctypes.WinError(ctypes.get_last_error(), message)

    def _raise_ntstatus(status: int, message: str) -> None:
        error = int(_ntdll.RtlNtStatusToDosError(status & 0xFFFFFFFF))
        raise ctypes.WinError(
            error,
            f"{message} (NTSTATUS=0x{status & 0xFFFFFFFF:08X})",
        )

    class _WindowsDirectoryBackend(_DirectoryBackend):
        def __init__(self, handle: int) -> None:
            self._handle = handle

        @classmethod
        def open(cls, path: Path) -> _WindowsDirectoryBackend:
            handle = _kernel32.CreateFileW(
                str(path),
                _FILE_LIST_DIRECTORY
                | _FILE_ADD_FILE
                | _FILE_ADD_SUBDIRECTORY
                | _FILE_READ_ATTRIBUTES
                | _SYNCHRONIZE,
                _FILE_SHARE_ALL,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if handle == _INVALID_HANDLE_VALUE:
                _raise_last_error("could not open directory handle")
            value = int(handle)
            try:
                information = _ByHandleFileInformation()
                if not _kernel32.GetFileInformationByHandle(
                    wintypes.HANDLE(value), ctypes.byref(information)
                ):
                    _raise_last_error("could not inspect directory handle")
                if information.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                    raise OSError("directory handle targets a reparse point")
                return cls(value)
            except BaseException:
                _kernel32.CloseHandle(wintypes.HANDLE(value))
                raise

        def _create_relative(
            self,
            name: str,
            *,
            directory: bool,
            disposition: int,
            readable: bool = False,
        ) -> int:
            _validate_leaf(name)
            name_buffer = ctypes.create_unicode_buffer(name)
            encoded_length = len(name.encode("utf-16-le"))
            unicode_name = _UnicodeString(
                encoded_length,
                encoded_length + 2,
                ctypes.cast(name_buffer, wintypes.LPWSTR),
            )
            attributes = _ObjectAttributes(
                ctypes.sizeof(_ObjectAttributes),
                self._handle,
                ctypes.pointer(unicode_name),
                _OBJ_CASE_INSENSITIVE | _OBJ_DONT_REPARSE,
                None,
                None,
            )
            io_status = _IoStatusBlock()
            result = wintypes.HANDLE()
            desired = _SYNCHRONIZE | _FILE_READ_ATTRIBUTES | _FILE_WRITE_ATTRIBUTES | _DELETE
            options = _FILE_SYNCHRONOUS_IO_NONALERT | _FILE_OPEN_REPARSE_POINT
            if directory:
                desired |= _FILE_LIST_DIRECTORY | _FILE_ADD_FILE | _FILE_ADD_SUBDIRECTORY
                options |= _FILE_DIRECTORY_FILE
            else:
                desired |= _FILE_READ_DATA if readable else _FILE_WRITE_DATA
                options |= _FILE_NON_DIRECTORY_FILE
            status = int(
                _ntdll.NtCreateFile(
                    ctypes.byref(result),
                    desired,
                    ctypes.byref(attributes),
                    ctypes.byref(io_status),
                    None,
                    _FILE_ATTRIBUTE_NORMAL,
                    _FILE_SHARE_ALL,
                    disposition,
                    options,
                    None,
                    0,
                )
            )
            if status < 0:
                _raise_ntstatus(status, "handle-relative create failed")
            assert result.value is not None
            return int(result.value)

        def mkdir_child(self, name: str, *, exist_ok: bool) -> _WindowsDirectoryBackend:
            disposition = _FILE_OPEN_IF if exist_ok else _FILE_CREATE
            return _WindowsDirectoryBackend(
                self._create_relative(name, directory=True, disposition=disposition)
            )

        def open_child(self, name: str) -> _WindowsDirectoryBackend:
            return _WindowsDirectoryBackend(
                self._create_relative(name, directory=True, disposition=_FILE_OPEN)
            )

        def atomic_replace_bytes(
            self,
            name: str,
            payload: bytes,
            *,
            replace: bool,
            pre_publish: Callable[[], None] | None,
        ) -> None:
            _validate_leaf(name)
            temporary = f".{name}.{secrets.token_hex(8)}.tmp"
            handle = self._create_relative(temporary, directory=False, disposition=_FILE_CREATE)
            try:
                written = wintypes.DWORD()
                data = ctypes.create_string_buffer(payload)
                if not _kernel32.WriteFile(
                    wintypes.HANDLE(handle),
                    data,
                    len(payload),
                    ctypes.byref(written),
                    None,
                ) or written.value != len(payload):
                    _raise_last_error("journal temporary write failed")
                if not _kernel32.FlushFileBuffers(wintypes.HANDLE(handle)):
                    _raise_last_error("journal temporary flush failed")
                if pre_publish is not None:
                    pre_publish()
                rename_handle = _kernel32.ReOpenFile(
                    wintypes.HANDLE(handle),
                    _DELETE | _FILE_WRITE_ATTRIBUTES | _SYNCHRONIZE,
                    _FILE_SHARE_ALL,
                    _FILE_FLAG_OPEN_REPARSE_POINT,
                )
                if rename_handle == _INVALID_HANDLE_VALUE:
                    _raise_last_error("journal temporary reopen failed")
                assert rename_handle is not None
                old_handle = handle
                handle = int(rename_handle)
                self._close_native_handle(old_handle, "journal temporary close failed")
                self._rename_relative(handle, name, replace=replace)
            except BaseException as primary:
                try:
                    self._delete_on_close(handle)
                except BaseException as cleanup:
                    primary.add_note(f"temporary cleanup failed: {cleanup}")
                try:
                    self._close_native_handle(handle, "journal temporary close failed")
                except BaseException as close_error:
                    primary.add_note(f"temporary handle close failed: {close_error}")
                raise
            else:
                self._close_native_handle(handle, "journal temporary close failed")

        @staticmethod
        def _close_native_handle(handle: int, message: str) -> None:
            if not _kernel32.CloseHandle(wintypes.HANDLE(handle)):
                _raise_last_error(message)

        @staticmethod
        def _delete_on_close(handle: int) -> None:
            information = _FileDispositionInfo(1)
            io_status = _IoStatusBlock()
            status = int(
                _ntdll.NtSetInformationFile(
                    wintypes.HANDLE(handle),
                    ctypes.byref(io_status),
                    ctypes.byref(information),
                    ctypes.sizeof(information),
                    _FILE_DISPOSITION_INFORMATION,
                )
            )
            if status < 0:
                _raise_ntstatus(status, "journal temporary cleanup failed")

        def _rename_relative(self, handle: int, name: str, *, replace: bool) -> None:
            encoded = name.encode("utf-16-le")
            offset = _FileRenameInfoEx.FileName.offset
            size = max(ctypes.sizeof(_FileRenameInfoEx), offset + len(encoded))
            buffer = ctypes.create_string_buffer(size)
            information = ctypes.cast(buffer, ctypes.POINTER(_FileRenameInfoEx)).contents
            information.Flags = _FILE_RENAME_POSIX_SEMANTICS
            if replace:
                information.Flags |= _FILE_RENAME_REPLACE_IF_EXISTS
            information.RootDirectory = None
            information.FileNameLength = len(encoded)
            ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
            io_status = _IoStatusBlock()
            status = int(
                _ntdll.NtSetInformationFile(
                    wintypes.HANDLE(handle),
                    ctypes.byref(io_status),
                    ctypes.byref(buffer),
                    size,
                    _FILE_RENAME_INFORMATION_EX,
                )
            )
            if status < 0:
                _raise_ntstatus(status, "handle-relative journal replace failed")

        def read_bytes(self, name: str) -> bytes:
            return self.read_bytes_with_identity(name)[0]

        def read_bytes_with_identity(self, name: str) -> tuple[bytes, tuple[int, ...]]:
            _validate_leaf(name)
            handle = self._create_relative(
                name, directory=False, disposition=_FILE_OPEN, readable=True
            )
            try:
                before = self._file_identity(handle)
                chunks: list[bytes] = []
                while True:
                    buffer = ctypes.create_string_buffer(65536)
                    read = wintypes.DWORD()
                    if not _kernel32.ReadFile(
                        wintypes.HANDLE(handle),
                        buffer,
                        len(buffer),
                        ctypes.byref(read),
                        None,
                    ):
                        _raise_last_error("handle-relative read failed")
                    if read.value == 0:
                        after = self._file_identity(handle)
                        current_handle = self._create_relative(
                            name,
                            directory=False,
                            disposition=_FILE_OPEN,
                            readable=True,
                        )
                        try:
                            current = self._file_identity(current_handle)
                        finally:
                            _kernel32.CloseHandle(wintypes.HANDLE(current_handle))
                        if before != after or after != current:
                            raise OSError("handle-relative file identity changed")
                        return b"".join(chunks), before
                    chunks.append(buffer.raw[: read.value])
            finally:
                _kernel32.CloseHandle(wintypes.HANDLE(handle))

        def child_identity(self, name: str) -> tuple[int, ...]:
            _validate_leaf(name)
            try:
                handle = self._create_relative(name, directory=True, disposition=_FILE_OPEN)
            except OSError:
                handle = self._create_relative(
                    name,
                    directory=False,
                    disposition=_FILE_OPEN,
                    readable=True,
                )
            try:
                return self._file_identity(handle)
            finally:
                self._close_native_handle(handle, "identity handle close failed")

        def list_names(self) -> tuple[str, ...]:
            names: list[str] = []
            restart_scan = True
            while True:
                buffer = ctypes.create_string_buffer(65536)
                io_status = _IoStatusBlock()
                status = int(
                    _ntdll.NtQueryDirectoryFile(
                        wintypes.HANDLE(self._handle),
                        None,
                        None,
                        None,
                        ctypes.byref(io_status),
                        ctypes.byref(buffer),
                        len(buffer),
                        12,  # FileNamesInformation
                        False,
                        None,
                        restart_scan,
                    )
                )
                unsigned_status = status & 0xFFFFFFFF
                if unsigned_status == 0x80000006:  # STATUS_NO_MORE_FILES
                    break
                if unsigned_status not in {0, 0x80000005}:  # STATUS_BUFFER_OVERFLOW
                    _raise_ntstatus(status, "directory enumeration failed")
                used = int(io_status.Information)
                if used <= 0:
                    raise OSError(errno.EIO, "directory enumeration returned no data")
                names.extend(_parse_file_names_information(buffer.raw, used))
                restart_scan = False
            return tuple(sorted(names))

        def rename_child(self, source: str, destination: str) -> None:
            _validate_leaf(source)
            _validate_leaf(destination)
            try:
                handle = self._create_relative(source, directory=True, disposition=_FILE_OPEN)
            except OSError:
                handle = self._create_relative(
                    source,
                    directory=False,
                    disposition=_FILE_OPEN,
                    readable=True,
                )
            try:
                self._rename_relative(handle, destination, replace=False)
            finally:
                self._close_native_handle(handle, "directory rename handle close failed")

        def remove_tree(self, name: str) -> None:
            _validate_leaf(name)
            child = self.open_child(name)
            try:
                for entry in child.list_names():
                    try:
                        nested = child.open_child(entry)
                    except OSError:
                        file_handle = child._create_relative(
                            entry,
                            directory=False,
                            disposition=_FILE_OPEN,
                            readable=True,
                        )
                        try:
                            child._delete_on_close(file_handle)
                        finally:
                            child._close_native_handle(
                                file_handle, "file delete handle close failed"
                            )
                    else:
                        nested.close()
                        child.remove_tree(entry)
                child._delete_on_close(child._handle)
            finally:
                child.close()

        def remove_tree_if_identity(
            self, name: str, expected: tuple[int, ...]
        ) -> None:
            _validate_leaf(name)
            quarantine = f".{name}.{secrets.token_hex(8)}.delete"
            self.rename_child(name, quarantine)
            if self.child_identity(quarantine) != expected:
                try:
                    self.child_identity(name)
                except OSError:
                    self.rename_child(quarantine, name)
                else:
                    changed = OSError(
                        errno.ESTALE,
                        "replacement directory was quarantined while canonical name exists",
                    )
                    changed.add_note(f"quarantine retained as {quarantine}")
                    raise changed
                raise OSError(errno.ESTALE, "directory identity changed before deletion")
            self.remove_tree(quarantine)

        def remove_file(self, name: str) -> None:
            _validate_leaf(name)
            handle = self._create_relative(
                name,
                directory=False,
                disposition=_FILE_OPEN,
                readable=True,
            )
            try:
                self._delete_on_close(handle)
            finally:
                self._close_native_handle(handle, "file delete handle close failed")

        def remove_file_if_identity(self, name: str, expected: tuple[int, ...]) -> None:
            _validate_leaf(name)
            handle = self._create_relative(
                name,
                directory=False,
                disposition=_FILE_OPEN,
                readable=True,
            )
            try:
                if self._file_identity(handle) != expected:
                    raise OSError(errno.ESTALE, "file identity changed before deletion")
                self._delete_on_close(handle)
            finally:
                self._close_native_handle(handle, "file delete handle close failed")

        @staticmethod
        def _file_identity(handle: int) -> tuple[int, int, int, int]:
            information = _ByHandleFileInformation()
            if not _kernel32.GetFileInformationByHandle(
                wintypes.HANDLE(handle), ctypes.byref(information)
            ):
                _raise_last_error("could not inspect handle-relative file identity")
            if information.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("handle-relative file is a reparse point")
            file_index = (information.nFileIndexHigh << 32) | information.nFileIndexLow
            size = (information.nFileSizeHigh << 32) | information.nFileSizeLow
            return (
                information.dwVolumeSerialNumber,
                file_index,
                size,
                information.dwFileAttributes,
            )

        def identity(self) -> tuple[int, int]:
            information = _ByHandleFileInformation()
            if not _kernel32.GetFileInformationByHandle(
                wintypes.HANDLE(self._handle), ctypes.byref(information)
            ):
                _raise_last_error("could not inspect directory handle identity")
            file_index = (information.nFileIndexHigh << 32) | information.nFileIndexLow
            return (information.dwVolumeSerialNumber, file_index)

        def close(self) -> None:
            if self._handle:
                if not _kernel32.CloseHandle(wintypes.HANDLE(self._handle)):
                    _raise_last_error("directory handle close failed")
                self._handle = 0


class ParentDirectoryHandle:
    def __init__(self, backend: _DirectoryBackend) -> None:
        self._backend = backend

    @classmethod
    def open(cls, path: Path) -> ParentDirectoryHandle:
        if os.name == "nt":
            result = cls(_WindowsDirectoryBackend.open(path))
        else:
            result = cls(_PosixDirectoryBackend.open(path))
        try:
            result.verify_path(path)
        except BaseException:
            result.close()
            raise
        return result

    def mkdir_child(self, name: str, *, exist_ok: bool) -> ParentDirectoryHandle:
        _validate_leaf(name)
        return ParentDirectoryHandle(self._backend.mkdir_child(name, exist_ok=exist_ok))

    def open_child(self, name: str) -> ParentDirectoryHandle:
        _validate_leaf(name)
        return ParentDirectoryHandle(self._backend.open_child(name))

    def atomic_replace_bytes(
        self,
        name: str,
        payload: bytes,
        *,
        replace: bool = True,
        pre_publish: Callable[[], None] | None = None,
    ) -> None:
        _validate_leaf(name)
        self._backend.atomic_replace_bytes(
            name, payload, replace=replace, pre_publish=pre_publish
        )

    def read_bytes(self, name: str) -> bytes:
        _validate_leaf(name)
        return self._backend.read_bytes(name)

    def read_bytes_with_identity(self, name: str) -> tuple[bytes, tuple[int, ...]]:
        _validate_leaf(name)
        return self._backend.read_bytes_with_identity(name)

    def child_identity(self, name: str) -> tuple[int, ...]:
        _validate_leaf(name)
        return self._backend.child_identity(name)

    def list_names(self) -> tuple[str, ...]:
        names = self._backend.list_names()
        for name in names:
            _validate_leaf(name)
        return names

    def rename_child(self, source: str, destination: str) -> None:
        _validate_leaf(source)
        _validate_leaf(destination)
        self._backend.rename_child(source, destination)

    def remove_tree(self, name: str) -> None:
        _validate_leaf(name)
        self._backend.remove_tree(name)

    def remove_tree_if_identity(self, name: str, expected: tuple[int, ...]) -> None:
        _validate_leaf(name)
        self._backend.remove_tree_if_identity(name, expected)

    def remove_file(self, name: str) -> None:
        _validate_leaf(name)
        self._backend.remove_file(name)

    def remove_file_if_identity(self, name: str, expected: tuple[int, ...]) -> None:
        _validate_leaf(name)
        self._backend.remove_file_if_identity(name, expected)

    def verify_path(self, path: Path) -> None:
        value = path.stat(follow_symlinks=False)
        if (value.st_dev, value.st_ino) != self._backend.identity():
            raise OSError("directory pathname no longer identifies the open parent handle")

    def close(self) -> None:
        self._backend.close()

    def __enter__(self) -> ParentDirectoryHandle:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
