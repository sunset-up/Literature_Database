import json
import os
from datetime import UTC, datetime
from pathlib import Path

import psutil
import pytest

from literature_pipeline.conversion.temp_workdir import TempWorkdir
from literature_pipeline.domain.contracts import LockIdentity, TempWorkdirKind


def _lock(tmp_path: Path, run_id: str) -> LockIdentity:
    return LockIdentity(
        vault=tmp_path / "vault",
        lock_path=tmp_path / "lock",
        run_id=run_id,
        pid=os.getpid(),
        process_started_at=datetime.fromtimestamp(psutil.Process().create_time(), UTC),
    )


def test_marker_owner_schema_and_item_directories(tmp_path: Path) -> None:
    workdir = TempWorkdir.create(
        "run-1", _lock(tmp_path, "run-1"), TempWorkdirKind.MARKER_WORKDIR, tmp_path
    )
    owner = json.loads((workdir.root / ".owner.json").read_text(encoding="utf-8"))
    assert set(owner) == {
        "schema_version",
        "run_id",
        "pid",
        "process_started_at",
        "created_at",
        "kind",
    }
    assert owner["kind"] == "marker_workdir"
    assert owner["pid"] == os.getpid()
    assert workdir.item_marker_dir("ABCD2345") == workdir.root / "ABCD2345" / "marker"
    assert workdir.item_marker_dir("EFGH6789") != workdir.item_marker_dir("ABCD2345")


def test_diagnostic_owner_uses_current_process_and_has_no_item_directory(tmp_path: Path) -> None:
    workdir = TempWorkdir.create("doctor-1", None, TempWorkdirKind.DIAGNOSTIC_WORKDIR, tmp_path)
    owner = json.loads((workdir.root / ".owner.json").read_text(encoding="utf-8"))
    assert owner["kind"] == "diagnostic_workdir"
    assert owner["pid"] == os.getpid()
    with pytest.raises(ValueError):
        workdir.item_marker_dir("ABCD2345")


def test_marker_workdir_requires_matching_lock(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        TempWorkdir.create("run-1", None, TempWorkdirKind.MARKER_WORKDIR, tmp_path)
    with pytest.raises(ValueError):
        TempWorkdir.create(
            "run-1", _lock(tmp_path, "different"), TempWorkdirKind.MARKER_WORKDIR, tmp_path
        )


def test_marker_workdir_cannot_be_created_inside_vault(tmp_path: Path) -> None:
    lock = _lock(tmp_path, "run-1")
    lock.vault.mkdir()
    with pytest.raises(ValueError):
        TempWorkdir.create("run-1", lock, TempWorkdirKind.MARKER_WORKDIR, lock.vault)


def test_item_marker_dir_rejects_preexisting_reparse_before_writing(
    tmp_path: Path, monkeypatch
) -> None:
    workdir = TempWorkdir.create(
        "run-1", _lock(tmp_path, "run-1"), TempWorkdirKind.MARKER_WORKDIR, tmp_path
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(
        TempWorkdir,
        "_is_reparse_or_symlink",
        staticmethod(lambda path: path.name == "ABCD2345"),
    )
    with pytest.raises(ValueError):
        workdir.item_marker_dir("ABCD2345")
    assert list(outside.iterdir()) == []
    assert not (workdir.root / "ABCD2345" / "marker").exists()


def test_create_rejects_preexisting_reparse_namespace_before_run_write(
    tmp_path: Path, monkeypatch
) -> None:
    namespace = tmp_path / "literature-pipeline"
    namespace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(
        TempWorkdir,
        "_is_reparse_or_symlink",
        staticmethod(lambda path: path == namespace),
    )
    with pytest.raises(ValueError):
        TempWorkdir.create(
            "run-1", _lock(tmp_path, "run-1"), TempWorkdirKind.MARKER_WORKDIR, tmp_path
        )
    assert not (namespace / "run-1").exists()
    assert list(outside.iterdir()) == []


def test_cleanup_is_best_effort(tmp_path: Path, monkeypatch) -> None:
    workdir = TempWorkdir.create("doctor-1", None, TempWorkdirKind.DIAGNOSTIC_WORKDIR, tmp_path)
    monkeypatch.setattr("shutil.rmtree", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()))
    assert workdir.cleanup() is False
