from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import field_validator

from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.domain.models import ModelRoot


def _pipeline_error(code: ErrorCode, message: str, suggestion: str) -> PipelineError:
    return PipelineError(
        ErrorProblem(code=code, message=message, suggestion=suggestion, retryable=True)
    )


def _sha256(value: str) -> str:
    normalized = value.lower()
    if len(normalized) != 64 or any(
        character not in "0123456789abcdef" for character in normalized
    ):
        raise ValueError("expected SHA-256 digest")
    return normalized


class _FileEntry(StrictModel):
    root_id: str
    relative_path: str
    size: int
    mtime_ns: int
    file_identity: str | None
    sha256: str

    _validate_sha256 = field_validator("sha256")(_sha256)

    @property
    def identity_tuple(self) -> tuple[int, int, str | None]:
        return (self.size, self.mtime_ns, self.file_identity)


class _CacheDocument(StrictModel):
    schema_version: Literal[1]
    model_id: str
    model_set_key: str
    files: tuple[_FileEntry, ...]
    aggregate_sha256: str
    verified_at: str

    _validate_key = field_validator("model_set_key")(_sha256)
    _validate_aggregate = field_validator("aggregate_sha256")(_sha256)


class _ScannedFile(StrictModel):
    root_id: str
    relative_path: str
    absolute_path: Path
    root_path: Path
    size: int
    mtime_ns: int
    file_identity: str | None

    @property
    def identity_tuple(self) -> tuple[int, int, str | None]:
        return (self.size, self.mtime_ns, self.file_identity)


class _Snapshot(StrictModel):
    model_set_key: str
    files: tuple[_ScannedFile, ...]


class ModelFingerprintCache:
    def __init__(self, state_root: Path) -> None:
        self._cache_root = state_root / "model-fingerprints" / "v1"
        self._memory: dict[str, _CacheDocument] = {}

    def resolve(
        self, model_id: str, roots: tuple[ModelRoot, ...], force_rehash: bool = False
    ) -> str:
        if not model_id:
            raise _pipeline_error(
                ErrorCode.MODEL_IDENTITY_UNAVAILABLE,
                "Marker model identity is unavailable.",
                "Run the Marker compatibility diagnostic.",
            )
        try:
            snapshot = self._scan_metadata(model_id, roots)
            if not snapshot.files:
                raise ValueError("model set contains no files")
            cached = (
                None if force_rehash else self._load_valid_cache(snapshot.model_set_key, model_id)
            )
            previous_by_key = (
                {(entry.root_id, entry.relative_path): entry for entry in cached.files}
                if cached is not None
                else {}
            )
            entries: list[_FileEntry] = []
            for file in snapshot.files:
                previous = previous_by_key.get((file.root_id, file.relative_path))
                if previous is not None and previous.identity_tuple == file.identity_tuple:
                    digest = previous.sha256
                    size, mtime_ns, file_identity = file.identity_tuple
                else:
                    digest, stable_stat = self._stable_hash(file)
                    size, mtime_ns, file_identity = self._stat_tuple(stable_stat)
                entries.append(
                    _FileEntry(
                        root_id=file.root_id,
                        relative_path=file.relative_path,
                        size=size,
                        mtime_ns=mtime_ns,
                        file_identity=file_identity,
                        sha256=digest,
                    )
                )
            aggregate = self._aggregate(model_id, entries)
            self._validate_unchanged(snapshot, entries)
            document = _CacheDocument(
                schema_version=1,
                model_id=model_id,
                model_set_key=snapshot.model_set_key,
                files=tuple(entries),
                aggregate_sha256=aggregate,
                verified_at=datetime.now(UTC)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
            )
            self._atomic_write(document)
            self._memory[snapshot.model_set_key] = document
            return f"cache-sha256:{aggregate}"
        except PipelineError:
            raise
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            raise _pipeline_error(
                ErrorCode.CONVERTER_FINGERPRINT_INVALID,
                "Converter model fingerprint could not be established.",
                "Finish model downloads and rerun the diagnostic.",
            ) from exc

    def _scan_metadata(self, model_id: str, roots: tuple[ModelRoot, ...]) -> _Snapshot:
        resolved_roots: list[tuple[str, Path]] = []
        seen_ids: set[str] = set()
        for root in sorted(roots, key=lambda value: value.root_id):
            if root.root_id in seen_ids:
                raise ValueError("duplicate root_id")
            seen_ids.add(root.root_id)
            resolved_roots.append((root.root_id, root.path.resolve(strict=True)))
        key_payload = {
            "model_id": model_id,
            "normalized_real_model_roots": sorted(str(path) for _, path in resolved_roots),
        }
        model_set_key = hashlib.sha256(self._canonical(key_payload)).hexdigest()
        files: list[_ScannedFile] = []
        for root_id, root_path in resolved_roots:
            for path in sorted((item for item in root_path.rglob("*") if item.is_file()), key=str):
                lexical_path = path
                path_stat = lexical_path.lstat()
                if stat.S_ISLNK(path_stat.st_mode):
                    raise ValueError("model file is a symbolic link")
                resolved = lexical_path.resolve(strict=True)
                if not resolved.is_relative_to(root_path):
                    raise ValueError("model file escapes root")
                files.append(
                    _ScannedFile(
                        root_id=root_id,
                        relative_path=lexical_path.relative_to(root_path).as_posix(),
                        absolute_path=lexical_path,
                        root_path=root_path,
                        size=path_stat.st_size,
                        mtime_ns=path_stat.st_mtime_ns,
                        file_identity=self._file_identity(path_stat),
                    )
                )
        files.sort(key=lambda value: (value.root_id, value.relative_path))
        return _Snapshot(model_set_key=model_set_key, files=tuple(files))

    def _load_valid_cache(self, key: str, model_id: str) -> _CacheDocument | None:
        cached = self._memory.get(key)
        if cached is None:
            try:
                cached = _CacheDocument.model_validate_json(
                    (self._cache_root / f"{key}.json").read_bytes()
                )
            except (OSError, UnicodeError, ValueError):
                return None
        if cached.model_id != model_id or cached.model_set_key != key:
            return None
        if cached.aggregate_sha256 != self._aggregate(model_id, list(cached.files)):
            return None
        self._memory[key] = cached
        return cached

    def _stable_hash(self, file: _ScannedFile) -> tuple[str, os.stat_result]:
        for _attempt in range(2):
            resolved_before, before = self._secure_path_stat(
                file.absolute_path, file.root_path
            )
            digest = self._hash_file(file.absolute_path, file.root_path)
            resolved_after, after = self._secure_path_stat(
                file.absolute_path, file.root_path
            )
            if (
                resolved_before == resolved_after
                and self._stat_tuple(before) == self._stat_tuple(after)
            ):
                return digest, after
        raise ValueError("model file changed while hashing")

    def _hash_file(self, path: Path, root_path: Path) -> str:
        resolved_before, path_before = self._secure_path_stat(path, root_path)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor: int | None = None
        try:
            descriptor = os.open(path, flags)
            handle_before = os.fstat(descriptor)
            if self._stat_tuple(handle_before) != self._stat_tuple(path_before):
                raise ValueError("model file changed while it was being opened")
            digest = hashlib.sha256()
            while chunk := os.read(descriptor, 1024 * 1024):
                digest.update(chunk)
            handle_after = os.fstat(descriptor)
            resolved_after, path_after = self._secure_path_stat(path, root_path)
            if not (
                resolved_before == resolved_after
                and self._stat_tuple(handle_before)
                == self._stat_tuple(handle_after)
                == self._stat_tuple(path_after)
            ):
                raise ValueError("model file changed while it was being read")
            return digest.hexdigest()
        finally:
            if descriptor is not None:
                with suppress(OSError):
                    os.close(descriptor)

    def _validate_unchanged(
        self, snapshot: _Snapshot, entries: list[_FileEntry]
    ) -> None:
        files = {
            (file.root_id, file.relative_path): file
            for file in snapshot.files
        }
        for entry in entries:
            file = files[(entry.root_id, entry.relative_path)]
            _, current = self._secure_path_stat(file.absolute_path, file.root_path)
            if self._stat_tuple(current) != entry.identity_tuple:
                raise ValueError("model file changed before cache write")

    def _atomic_write(self, document: _CacheDocument) -> None:
        self._cache_root.mkdir(parents=True, exist_ok=True)
        target = self._cache_root / f"{document.model_set_key}.json"
        payload = self._canonical(document.model_dump(mode="json")) + b"\n"
        descriptor, temporary_name = tempfile.mkstemp(
            dir=self._cache_root,
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            with suppress(FileNotFoundError):
                temporary.unlink()

    @staticmethod
    def _secure_path_stat(path: Path, root_path: Path) -> tuple[Path, os.stat_result]:
        path_stat = path.lstat()
        if stat.S_ISLNK(path_stat.st_mode):
            raise ValueError("model file is a symbolic link")
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root_path):
            raise ValueError("model file escapes root")
        return resolved, path_stat

    @staticmethod
    def _file_identity(value: os.stat_result) -> str | None:
        device = getattr(value, "st_dev", None)
        inode = getattr(value, "st_ino", None)
        return None if device is None or inode is None else f"{device}:{inode}"

    @classmethod
    def _stat_tuple(cls, value: os.stat_result) -> tuple[int, int, str | None]:
        return (value.st_size, value.st_mtime_ns, cls._file_identity(value))

    @staticmethod
    def _canonical(value: object) -> bytes:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )

    def _aggregate(self, model_id: str, entries: list[_FileEntry]) -> str:
        payload = {
            "model_id": model_id,
            "files": [
                {
                    "root_id": entry.root_id,
                    "relative_path": entry.relative_path,
                    "sha256": entry.sha256,
                }
                for entry in entries
            ],
        }
        return hashlib.sha256(self._canonical(payload)).hexdigest()
