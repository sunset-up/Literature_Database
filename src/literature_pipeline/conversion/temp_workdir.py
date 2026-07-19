from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import psutil  # type: ignore[import-untyped]
from pydantic import TypeAdapter, field_serializer, field_validator

from literature_pipeline.domain.base import StrictModel
from literature_pipeline.domain.contracts import LockIdentity, TempWorkdirKind
from literature_pipeline.domain.models import ZoteroKey

_ZOTERO_KEY = TypeAdapter(ZoteroKey)
_REPARSE_POINT = 0x400


class TempWorkdirOwner(StrictModel):
    schema_version: Literal[1]
    run_id: str
    pid: int
    process_started_at: datetime
    created_at: datetime
    kind: TempWorkdirKind

    @field_validator("process_started_at", "created_at")
    @classmethod
    def require_aware_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("owner timestamps must be timezone-aware")
        return value.astimezone(UTC)

    @field_serializer("process_started_at", "created_at")
    def serialize_timestamp(self, value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class TempWorkdir:
    def __init__(self, root: Path, owner: TempWorkdirOwner) -> None:
        self.root = root
        self.owner = owner

    @classmethod
    def create(
        cls,
        run_id: str,
        lock_identity: LockIdentity | None,
        kind: TempWorkdirKind,
        temp_root: Path | None = None,
    ) -> TempWorkdir:
        if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
            raise ValueError("run_id must be a safe leaf name")
        if kind is TempWorkdirKind.MARKER_WORKDIR:
            if lock_identity is None or lock_identity.run_id != run_id:
                raise ValueError("marker workdir requires a matching lock identity")
            cls._validate_current_process(
                lock_identity.pid, lock_identity.process_started_at
            )
            pid = lock_identity.pid
            process_started_at = lock_identity.process_started_at
        elif kind is TempWorkdirKind.DIAGNOSTIC_WORKDIR:
            if lock_identity is not None:
                raise ValueError("diagnostic workdir must not use a write lock")
            pid = os.getpid()
            process_started_at = datetime.fromtimestamp(psutil.Process(pid).create_time(), UTC)
        else:  # pragma: no cover - strict enum makes this defensive
            raise ValueError("unsupported workdir kind")
        base = Path(tempfile.gettempdir()) if temp_root is None else temp_root
        base.mkdir(parents=True, exist_ok=True)
        resolved_base = base.resolve(strict=True)
        pipeline_root = resolved_base / "literature-pipeline"
        cls._reject_reparse(pipeline_root)
        pipeline_root.mkdir(exist_ok=True)
        cls._reject_reparse(pipeline_root)
        resolved_pipeline_root = pipeline_root.resolve(strict=True)
        if (
            resolved_pipeline_root != pipeline_root
            or resolved_pipeline_root.parent != resolved_base
        ):
            raise ValueError("pipeline temp namespace differs from resolved temp root")
        if lock_identity is not None and pipeline_root.is_relative_to(
            lock_identity.vault.resolve()
        ):
            raise ValueError("marker workdir must not be inside the Vault")
        root = pipeline_root / run_id
        root.mkdir(parents=True, exist_ok=False)
        owner = TempWorkdirOwner(
            schema_version=1,
            run_id=run_id,
            pid=pid,
            process_started_at=process_started_at,
            created_at=datetime.now(UTC),
            kind=kind,
        )
        cls._write_owner(root, owner)
        return cls(root, owner)

    @staticmethod
    def _write_owner(root: Path, owner: TempWorkdirOwner) -> None:
        target = root / ".owner.json"
        descriptor, temporary_name = tempfile.mkstemp(dir=root, prefix=".owner.", suffix=".tmp")
        temporary = Path(temporary_name)
        payload = (
            json.dumps(owner.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            with suppress(FileNotFoundError):
                temporary.unlink()

    def item_marker_dir(self, item_key: ZoteroKey) -> Path:
        if self.owner.kind is not TempWorkdirKind.MARKER_WORKDIR:
            raise ValueError("item marker directories require marker workdir kind")

        self._validate_root(self.root, self.owner)
        key = _ZOTERO_KEY.validate_python(item_key, strict=True)
        item_dir = self.root / key
        marker_dir = item_dir / "marker"
        if item_dir.parent.resolve(strict=True) != self.root.resolve(strict=True):
            raise ValueError("item directory parent differs from run root")
        self._reject_reparse(item_dir)
        item_dir.mkdir(exist_ok=True)
        self._reject_reparse(item_dir)
        if marker_dir.parent.resolve(strict=True) != item_dir.resolve(strict=True):
            raise ValueError("marker directory parent differs from item root")
        self._reject_reparse(marker_dir)
        marker_dir.mkdir(exist_ok=True)
        self._reject_reparse(marker_dir)
        return self.validate_item_marker_dir(marker_dir)

    @classmethod
    def validate_item_marker_dir(cls, marker_dir: Path) -> Path:
        if marker_dir.name != "marker" or len(marker_dir.parents) < 2:
            raise ValueError("marker directory shape is invalid")
        lexical_marker = marker_dir.absolute()
        item_dir = lexical_marker.parent
        run_root = item_dir.parent
        if run_root.parent.name != "literature-pipeline":
            raise ValueError("run root is outside the pipeline temp namespace")
        cls._reject_reparse(run_root.parent)
        cls._reject_reparse(run_root)
        cls._reject_reparse(item_dir)
        cls._reject_reparse(lexical_marker)
        owner = TempWorkdirOwner.model_validate_json(
            (run_root / ".owner.json").read_bytes()
        )
        cls._validate_root(run_root, owner)
        if owner.kind is not TempWorkdirKind.MARKER_WORKDIR:
            raise ValueError("owner kind is not marker workdir")
        _ZOTERO_KEY.validate_python(item_dir.name, strict=True)
        resolved_run = run_root.resolve(strict=True)
        resolved_item = item_dir.resolve(strict=True)
        resolved_marker = lexical_marker.resolve(strict=True)
        if resolved_item.parent != resolved_run or resolved_marker.parent != resolved_item:
            raise ValueError("marker directory escapes its exact owner root")
        return resolved_marker

    @classmethod
    def _validate_root(cls, root: Path, owner: TempWorkdirOwner) -> None:
        if root.name != owner.run_id or root.parent.name != "literature-pipeline":
            raise ValueError("owner run_id differs from run directory")
        cls._reject_reparse(root)
        cls._validate_current_process(owner.pid, owner.process_started_at)

    @staticmethod
    def _validate_current_process(pid: int, started_at: datetime) -> None:
        if pid != os.getpid():
            raise ValueError("owner process differs from current process")
        actual = datetime.fromtimestamp(psutil.Process(pid).create_time(), UTC)
        if abs((actual - started_at.astimezone(UTC)).total_seconds()) > 0.01:
            raise ValueError("owner process start time differs from current process")

    @classmethod
    def _reject_reparse(cls, path: Path) -> None:
        if os.path.lexists(path) and cls._is_reparse_or_symlink(path):
            raise ValueError("workdir path is a symlink or reparse point")

    @staticmethod
    def _is_reparse_or_symlink(path: Path) -> bool:
        value = path.lstat()
        attributes = getattr(value, "st_file_attributes", 0)
        return stat.S_ISLNK(value.st_mode) or bool(attributes & _REPARSE_POINT)

    def cleanup(self) -> bool:
        try:
            shutil.rmtree(self.root)
        except OSError:
            return False
        return True

    def __enter__(self) -> TempWorkdir:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.cleanup()
